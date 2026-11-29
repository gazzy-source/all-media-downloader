"""Binance Pay (USDT) orders: pay the owner's personal Pay ID, matched by amount.

Each order carries a unique 0.0001-0.0099 USDT suffix so an incoming payment
can be matched to exactly one buyer. Money is integer 1e-8 units, never floats.
Tables live in the quota SQLite file. This module only creates orders;
matching/polling and the Telegram flow are layered on top.
"""

from __future__ import annotations

import logging
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from random import randint

from bot import config
from bot.config import USDT_UNITS as UNITS
from bot.config import to_units
from bot.services import quota

log = logging.getLogger(__name__)

__all__ = ["UNITS", "to_units", "fmt_units", "enabled", "offers", "create_order",
           "pending_count"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS binance_orders (
    id TEXT PRIMARY KEY, user INTEGER NOT NULL, downloads INTEGER NOT NULL,
    units INTEGER NOT NULL, status TEXT NOT NULL,
    created REAL NOT NULL, expires REAL NOT NULL, tx TEXT);
CREATE INDEX IF NOT EXISTS binance_orders_status ON binance_orders(status, user);
CREATE TABLE IF NOT EXISTS binance_payments (
    transaction_id TEXT PRIMARY KEY, units INTEGER NOT NULL, currency TEXT,
    tx_time REAL, payer TEXT, outcome TEXT, order_id TEXT, raw TEXT);
CREATE TABLE IF NOT EXISTS binance_kv (k TEXT PRIMARY KEY, v TEXT);
"""

LATE_GRACE = 24 * 3600  # seconds a late payment is still honoured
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
            con.execute("UPDATE binance_orders SET status='replaced' "
                        "WHERE status='pending' AND user=?", (user,))
            # Pending amounts, plus expired/replaced ones still inside the late
            # grace: a late payment must not match a newer order's amount.
            taken = {r[0] for r in con.execute(
                "SELECT units FROM binance_orders WHERE status IN "
                "('pending','expired','replaced') AND expires>?", (now - LATE_GRACE,))}
            for _ in range(200):
                units = units_base + randint(1, 99) * 10_000
                if units not in taken:
                    break
            else:
                raise RuntimeError("busy")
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


def pending_count(now: float | None = None) -> int:
    now = time.time() if now is None else now
    with _write_lock, closing(_connect()) as con:
        _expire(con, now)
        return con.execute("SELECT COUNT(*) FROM binance_orders "
                           "WHERE status='pending'").fetchone()[0]


def _reset_for_tests(path: Path, *, packs=((100, 10**8),), pay_id="test-pay-id",
                     key="k", secret="s") -> None:
    global _PAY_ID, _KEY, _SECRET, _PACKS
    # shares quota's file; point both at the same path
    quota._PATH = path
    _PAY_ID, _KEY, _SECRET, _PACKS = pay_id, key, secret, packs
