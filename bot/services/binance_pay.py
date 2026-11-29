"""Binance Pay (USDT) orders: pay the owner's personal Pay ID, matched by amount.

Each order carries a unique 0.0001-0.0499 USDT suffix so an incoming payment
can be matched to exactly one buyer. Money is integer 1e-8 units, never floats.
Tables live in the quota SQLite file. This module only creates orders;
matching/polling and the Telegram flow are layered on top.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import logging
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path
from random import randint

from bot import config
from bot.config import USDT_UNITS as UNITS
from bot.config import to_units
from bot.services import quota

log = logging.getLogger(__name__)

__all__ = ["UNITS", "to_units", "fmt_units", "enabled", "offers", "create_order",
           "pending_count", "BinanceError", "fetch_transactions", "poll_once",
           "needs_poll", "credit_manually", "unannounced", "mark_announced", "pending_reviews",
           "pack_for_units"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS binance_orders (
    id TEXT PRIMARY KEY, user INTEGER NOT NULL, downloads INTEGER NOT NULL,
    units INTEGER NOT NULL, status TEXT NOT NULL,
    created REAL NOT NULL, expires REAL NOT NULL, tx TEXT);
CREATE INDEX IF NOT EXISTS binance_orders_status ON binance_orders(status, user);
CREATE TABLE IF NOT EXISTS binance_payments (
    transaction_id TEXT PRIMARY KEY, units INTEGER NOT NULL, currency TEXT,
    tx_time REAL, payer TEXT, outcome TEXT, order_id TEXT, raw TEXT,
    reason TEXT, notified INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS binance_kv (k TEXT PRIMARY KEY, v TEXT);
"""

LATE_GRACE = 24 * 3600  # seconds a late payment is still honoured
MAX_ORDERS_PER_USER = 5  # per LATE_GRACE window: a user cannot use up a pack's amounts
# Amount suffix: 1..SUFFIX_MAX steps of 0.0001 USDT (0.0001-0.0499, at most +5%
# on a 1 USDT pack). Four decimals only: more precision is not verified to be
# accepted by Binance Pay. 499 amounts per pack, each held for its order's life
# plus LATE_GRACE.
SUFFIX_STEP = 10_000  # 0.0001 USDT in units
SUFFIX_MAX = 499
_write_lock = threading.Lock()
_PAY_ID: str = config.BINANCE_PAY_ID
_KEY: str = config.BINANCE_API_KEY
_SECRET: str = config.BINANCE_API_SECRET
_PACKS: tuple[tuple[int, int], ...] = config.BINANCE_PACKS


def fmt_units(u: int) -> str:
    """100370000 -> '1.0037'; trailing zeros stripped, 4 decimals kept."""
    whole, frac = divmod(u, UNITS)
    return f"{whole}.{str(frac).rjust(8, '0').rstrip('0').ljust(4, '0')}"


def enabled() -> bool:
    return bool(_PAY_ID and _KEY and _SECRET)


def offers() -> tuple[tuple[int, int], ...]:
    """(downloads, units) packs sold for USDT that are also sold for Stars."""
    if not enabled():
        return ()
    sold = {n for n, _ in quota.PACKS}
    return tuple(p for p in _PACKS if p[0] in sold)


def _connect() -> sqlite3.Connection:
    quota._PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(quota._PATH), timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=FULL")  # paid records: survive a power cut
    con.executescript(_SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(binance_payments)")}
    for name, ddl in (("reason", "TEXT"), ("notified", "INTEGER NOT NULL DEFAULT 0")):
        if name not in cols:
            con.execute(f"ALTER TABLE binance_payments ADD COLUMN {name} {ddl}")
    return con


def _expire(con: sqlite3.Connection, now: float) -> None:
    con.execute("UPDATE binance_orders SET status='expired' "
                "WHERE status='pending' AND expires<=?", (now,))


def create_order(user: int, downloads: int, now: float | None = None) -> dict:
    """New pending order with a unique amount; replaces the user's open one."""
    units_base = dict(offers()).get(downloads)
    if units_base is None:
        raise ValueError(f"pack not offered: {downloads}")
    now = time.time() if now is None else now
    oid = secrets.token_hex(8)
    with _write_lock, closing(_connect()) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            _expire(con, now)
            open_ = con.execute(
                "SELECT * FROM binance_orders WHERE status='pending' AND user=? "
                "AND downloads=? AND expires>? ORDER BY created DESC LIMIT 1",
                (user, downloads, now)).fetchone()
            if open_ is not None:  # same pack tapped again: the same amount
                con.execute("COMMIT")
                return {k: open_[k] for k in ("id", "user", "downloads", "units", "status", "created", "expires")}
            if con.execute("SELECT COUNT(*) FROM binance_orders WHERE user=? AND created>?",
                           (user, now - LATE_GRACE)).fetchone()[0] >= MAX_ORDERS_PER_USER:
                raise RuntimeError("too_many")
            con.execute("UPDATE binance_orders SET status='replaced' "
                        "WHERE status='pending' AND user=?", (user,))
            # Every amount still inside the late grace, whatever its status: a
            # late or duplicate payment must not match a newer order's amount.
            taken = {r[0] for r in con.execute(
                "SELECT units FROM binance_orders WHERE expires>?", (now - LATE_GRACE,))}
            for _ in range(200):
                units = units_base + randint(1, SUFFIX_MAX) * SUFFIX_STEP
                if units not in taken:
                    break
            else:  # nearly full: pick from what is left; "busy" only when none is
                free = [units_base + s * SUFFIX_STEP for s in range(1, SUFFIX_MAX + 1)
                        if units_base + s * SUFFIX_STEP not in taken]
                if not free:
                    log.warning("binance: every amount of the %s-download pack is reserved",
                                downloads)
                    raise RuntimeError("busy")
                units = free[randint(0, len(free) - 1)]
            expires = now + config.BINANCE_ORDER_TTL_MIN * 60
            con.execute("INSERT INTO binance_orders (id, user, downloads, units, status, "
                        "created, expires) VALUES (?,?,?,?, 'pending', ?, ?)",
                        (oid, user, downloads, units, now, expires))
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    return {"id": oid, "user": user, "downloads": downloads, "units": units,
            "status": "pending", "created": now, "expires": expires}


def _order(oid: str) -> dict | None:
    with closing(_connect()) as con:
        r = con.execute("SELECT * FROM binance_orders WHERE id=?", (oid,)).fetchone()
    return dict(r) if r else None


def pack_for_units(units: int) -> int | None:
    """The offer a USDT amount pays for: base <= units <= base + the largest suffix."""
    hits = [n for n, base in offers() if base <= units <= base + SUFFIX_MAX * SUFFIX_STEP]
    return hits[0] if len(hits) == 1 else None


def pending_count(now: float | None = None) -> int:
    now = time.time() if now is None else now
    with _write_lock, closing(_connect()) as con:
        _expire(con, now)
        return con.execute("SELECT COUNT(*) FROM binance_orders "
                           "WHERE status='pending'").fetchone()[0]


class BinanceError(Exception):
    """The Binance API call failed or returned something unusable."""


_API = "https://api.binance.com/sapi/v1/pay/transactions"
_PAGE = 100
_MAX_LOOKBACK_MS = 85 * 24 * 3600 * 1000  # Binance keeps ~90 days
_OVERLAP_MS = 5 * 60 * 1000


def _http_detail(e: urllib.error.HTTPError) -> str:
    """'http 400: -2015 Invalid API-key...' from Binance's error body, <= 200 chars."""
    msg = f"http {e.code}"
    try:
        err = json.loads(e.read(2000).decode("utf-8", "replace"))
        if isinstance(err, dict) and ("code" in err or "msg" in err):
            msg += f": {err.get('code', '')} {err.get('msg', '')}".rstrip()
    except (OSError, ValueError, http.client.HTTPException):
        pass
    return msg[:200]


def fetch_transactions(start_ms: int, end_ms: int) -> list[dict]:
    """One signed, read-only call for Pay history rows in [start_ms, end_ms]."""
    qs = urllib.parse.urlencode({
        "startTime": start_ms, "endTime": end_ms, "limit": _PAGE,
        "recvWindow": 10000, "timestamp": int(time.time() * 1000)})
    sig = hmac.new(_SECRET.encode(), qs.encode(), hashlib.sha256).hexdigest()
    req = urllib.request.Request(f"{_API}?{qs}&signature={sig}",
                                 headers={"X-MBX-APIKEY": _KEY})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise BinanceError(_http_detail(e)) from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise BinanceError(f"{type(e).__name__}") from None
    if not isinstance(body, dict) or body.get("success") is False:
        raise BinanceError("api refused the request")
    data = body.get("data")
    if not isinstance(data, list):
        raise BinanceError("no data")
    return data


def _collect(fetch, start_ms: int, end_ms: int, out: dict[str, dict]) -> None:
    """Fill `out` with every row in the window, bisecting full pages."""
    rows = fetch(start_ms, end_ms)
    if len(rows) >= _PAGE and end_ms - start_ms >= 1000:
        mid = (start_ms + end_ms) // 2
        _collect(fetch, start_ms, mid, out)
        _collect(fetch, mid + 1, end_ms, out)
        return
    if len(rows) >= _PAGE:  # cannot split further: fail closed, retry next poll
        raise BinanceError(f"{len(rows)} rows inside one second")
    for r in rows:
        out[str(r.get("transactionId"))] = r


def _kv_get(con: sqlite3.Connection, k: str) -> str | None:
    r = con.execute("SELECT v FROM binance_kv WHERE k=?", (k,)).fetchone()
    return r[0] if r else None


def _parse(row: dict) -> tuple[str, int, float, bool, str] | None:
    """(tx, units, tx_time_seconds, supported, shown_amount) for an incoming C2C row.

    Outgoing, zero and non-C2C rows give None. Incoming rows that are not exact
    USDT amounts come back unsupported so an admin sees them; they never credit.
    """
    if row.get("orderType") != "C2C":
        return None
    try:
        t = int(row["transactionTime"]) / 1000  # Binance ms -> order seconds
        tx = str(row["transactionId"])
    except (KeyError, ValueError, TypeError):
        return None
    amount = str(row.get("amount", "")).strip()
    if not tx or not amount or amount.startswith("-"):
        return None
    try:
        units = to_units(amount)
    except (ValueError, TypeError):
        units = None
    if units == 0:
        return None
    if units is None or str(row.get("currency", "")).upper() != "USDT":
        return tx, units or 0, t, False, fmt_units(units) if units else amount
    return tx, units, t, True, fmt_units(units)


def _handle(row: dict, tx: str, units: int, t: float, now: float, supported: bool,
            shown: str) -> dict | None:
    with _write_lock, closing(_connect()) as con:
        if con.execute("SELECT 1 FROM binance_payments WHERE transaction_id=?",
                       (tx,)).fetchone():
            return None
        _expire(con, now)
        o = con.execute(
            "SELECT * FROM binance_orders WHERE units=? AND created<=? AND ? <= expires+? "
            "ORDER BY created DESC LIMIT 1", (units, t, t, LATE_GRACE),
        ).fetchone() if supported else None
        if not supported:
            outcome, reason = "review", "unsupported"
        elif o is None:
            outcome, reason = "review", "unmatched"
        elif o["status"] in ("paid", "review"):
            outcome, reason = "review", "already_paid"
        elif t > o["expires"]:
            outcome, reason = "review", "late"
        else:
            outcome, reason = "paid", "matched"
        if outcome == "paid":
            # Credit first, outside our own write transaction (quota writes the
            # same file): a crash before the rows below re-credits the same
            # charge id idempotently on the next overlapping scan. _write_lock
            # keeps create_order from interleaving.
            quota.add_pack(o["user"], o["user"], charge_id=f"binance:{tx}",
                           stars=0, downloads=o["downloads"])
        payer = str((row.get("payerInfo") or {}).get("binanceId", ""))
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute("INSERT INTO binance_payments (transaction_id, units, currency, "
                        "tx_time, payer, outcome, order_id, raw, reason) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (tx, units, str(row.get("currency", "")).upper(), t, payer, outcome,
                         o["id"] if o else None, json.dumps(row), reason))
            if o is not None and reason != "already_paid":
                con.execute("UPDATE binance_orders SET status=?, tx=? WHERE id=?",
                            (outcome, tx, o["id"]))
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    return {"kind": outcome, "user": o["user"] if o else None,
            "downloads": o["downloads"] if o else None,
            "order_id": o["id"] if o else None, "tx": tx,
            "amount": shown, "reason": reason, "units": units,
            "currency": str(row.get("currency", "")).upper()}


def poll_once(fetch=fetch_transactions, now: float | None = None) -> list[dict]:
    """Fetch new Pay history, match it to orders, return the new events."""
    now = time.time() if now is None else now
    now_ms = int(now * 1000)
    with closing(_connect()) as con:
        cursor = _kv_get(con, "cursor_ms")
        # Payable as of the last poll (or now, on a first run): after an outage
        # longer than the grace, an on-time payment made back then still counts.
        since = int(cursor) / 1000 if cursor else now
        oldest = con.execute("SELECT MIN(created) FROM binance_orders "
                             "WHERE expires>?", (since - LATE_GRACE,)).fetchone()[0]
    if cursor:
        cursor_ms = int(cursor)
        if oldest:
            # After an idle spell: nothing older than the oldest still-payable
            # order can pay for one, so personal transfers in between are skipped.
            cursor_ms = max(cursor_ms, min(now_ms, int(oldest * 1000)))
    else:
        # First run: only what happens from now on (plus the overlap, and back to
        # the oldest still-payable order) is ours; older personal transfers are not.
        cursor_ms = min(now_ms, int(oldest * 1000)) if oldest else now_ms
    start = max(cursor_ms - _OVERLAP_MS, now_ms - _MAX_LOOKBACK_MS)
    found: dict[str, dict] = {}
    _collect(fetch, start, now_ms, found)
    parsed = [p + (r,) for r in found.values() if (p := _parse(r))]
    events, newest = [], cursor_ms
    for tx, units, t, ok, shown, row in sorted(parsed, key=lambda p: p[2]):
        ev = _handle(row, tx, units, t, now, ok, shown)
        if ev:
            events.append(ev)
        newest = max(newest, int(row["transactionTime"]))
    if newest > cursor_ms:
        with _write_lock, closing(_connect()) as con:
            con.execute("INSERT OR REPLACE INTO binance_kv VALUES ('cursor_ms', ?)",
                        (str(newest),))
    return events


def needs_poll(now: float | None = None) -> bool:
    """Any order that could still be paid: open, or expired within the grace."""
    now = time.time() if now is None else now
    with closing(_connect()) as con:
        return con.execute(
            "SELECT 1 FROM binance_orders WHERE status IN ('pending','expired','replaced') "
            "AND expires>? LIMIT 1", (now - LATE_GRACE,)).fetchone() is not None


def unannounced() -> list[dict]:
    """Events (poll_once's shape) for payments not yet announced, oldest first."""
    with closing(_connect()) as con:
        rows = con.execute(
            "SELECT p.*, o.user AS o_user, o.downloads AS o_downloads FROM binance_payments p "
            "LEFT JOIN binance_orders o ON o.id = p.order_id "
            "WHERE p.notified=0 AND p.outcome IN ('paid','review') "
            "ORDER BY p.tx_time, p.rowid").fetchall()
    out = []
    for r in rows:
        try:
            shown = fmt_units(r["units"]) if r["units"] else str(json.loads(r["raw"]).get("amount", "0"))
        except (ValueError, TypeError, AttributeError):
            shown = fmt_units(r["units"] or 0)
        out.append({"kind": r["outcome"], "user": r["o_user"], "downloads": r["o_downloads"],
                    "order_id": r["order_id"], "tx": r["transaction_id"], "amount": shown,
                    "reason": r["reason"] or ("matched" if r["outcome"] == "paid" else "unmatched"),
                    "payer": r["payer"] or "", "units": r["units"] or 0,
                    "currency": r["currency"] or ""})
    return out


def pending_reviews(limit: int = 20) -> list[dict]:
    """Payments parked for the owner (outcome 'review'), oldest first."""
    with closing(_connect()) as con:
        rows = con.execute("SELECT * FROM binance_payments WHERE outcome='review' "
                           "ORDER BY tx_time, rowid LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        try:
            shown = fmt_units(r["units"]) if r["units"] else str(json.loads(r["raw"]).get("amount", "0"))
        except (ValueError, TypeError, AttributeError):
            shown = fmt_units(r["units"] or 0)
        out.append({"tx": r["transaction_id"], "amount": shown, "currency": r["currency"] or "",
                    "reason": r["reason"] or "unmatched", "time": r["tx_time"],
                    "payer": r["payer"] or ""})
    return out


def mark_announced(tx: str) -> None:
    with _write_lock, closing(_connect()) as con:
        con.execute("UPDATE binance_payments SET notified=1 WHERE transaction_id=?", (tx,))


def credit_manually(tx: str, user: int, downloads: int) -> dict:
    """Credit a payment parked for review. KeyError unknown tx, ValueError if done."""
    with _write_lock, closing(_connect()) as con:
        p = con.execute("SELECT outcome, order_id FROM binance_payments "
                        "WHERE transaction_id=?", (tx,)).fetchone()
        if p is None:
            raise KeyError(tx)
        if p["outcome"] != "review":
            raise ValueError("already credited")
        with closing(quota._connect()) as qcon:
            held = qcon.execute("SELECT account_id FROM charges WHERE charge_id=?",
                                (f"binance:{tx}",)).fetchone()
        if held is not None and held[0] != user:
            raise ValueError(f"already credited to {held[0]}")
        quota.add_pack(user, user, charge_id=f"binance:{tx}", stars=0, downloads=downloads)
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute("UPDATE binance_payments SET outcome='manual', notified=1 "
                        "WHERE transaction_id=?", (tx,))
            if p["order_id"]:
                con.execute("UPDATE binance_orders SET status='paid', tx=? WHERE id=? "
                            "AND status!='paid'", (tx, p["order_id"]))
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    return quota.status(user)


def _reset_for_tests(path: Path, *, packs=((100, 10**8),), pay_id="test-pay-id",
                     key="k", secret="s") -> None:
    global _PAY_ID, _KEY, _SECRET, _PACKS
    # shares quota's file; point both at the same path
    quota._PATH = path
    _PAY_ID, _KEY, _SECRET, _PACKS = pay_id, key, secret, packs
