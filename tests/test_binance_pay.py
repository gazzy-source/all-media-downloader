"""Binance Pay: config, exact money and order creation."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import io
import itertools
import json
import urllib.error
import urllib.parse

import pytest

from bot import config
from bot.services import binance_pay as bp
from bot.services import quota

U = 10**8


@pytest.fixture(autouse=True)
def ledger(tmp_path):
    quota._reset_for_tests(tmp_path / "q.sqlite3", packs=((100, 100),))
    bp._reset_for_tests(tmp_path / "q.sqlite3")
    yield
    quota.flush()
    quota._reset_for_tests(tmp_path / "unused.sqlite3", enabled=False)
    bp._reset_for_tests(tmp_path / "unused.sqlite3", pay_id="", key="", secret="")


def test_units_are_exact():
    assert bp.to_units("1.0037") == bp.to_units("1.00370000") == 100_370_000
    assert bp.fmt_units(100_370_000) == "1.0037"
    assert bp.fmt_units(U) == "1.0000"
    assert bp.fmt_units(50 * U) == "50.0000"
    assert bp.fmt_units(123_456_789) == "1.23456789"
    with pytest.raises(ValueError):
        bp.to_units("1e3")
    with pytest.raises(ValueError):
        bp.to_units("1.123456789")


def test_parse_usdt_packs():
    assert config.parse_usdt_packs("100:1,10000:50,bad,5:0") == ((100, U), (10000, 50 * U))


def test_parse_usdt_packs_rejects_unicode_digits():
    assert config.parse_usdt_packs("²:1,5:²,7:1") == ((7, U),)


def test_only_packs_also_sold_for_stars(tmp_path):
    bp._reset_for_tests(tmp_path / "q.sqlite3", packs=((100, U), (500, 5 * U)))
    assert bp.offers() == ((100, U),)


def test_disabled_without_keys(tmp_path):
    bp._reset_for_tests(tmp_path / "q.sqlite3", key="")
    assert bp.enabled() is False
    assert bp.offers() == ()


def test_amounts_unique_over_50_orders():
    units = {bp.create_order(u, 100)["units"] for u in range(1, 51)}
    assert len(units) == 50
    assert all(U < x <= U + 4_990_000 for x in units)  # 0.0001-0.0499 suffix


def test_second_tap_returns_the_same_open_order():
    a = bp.create_order(7, 100, now=T0)
    b = bp.create_order(7, 100, now=T0 + 30)
    assert a == b
    assert bp.pending_count(now=T0 + 30) == 1


def test_switching_packs_replaces_the_open_order(tmp_path):
    quota._reset_for_tests(tmp_path / "q.sqlite3", packs=((100, 100), (500, 500)))
    bp._reset_for_tests(tmp_path / "q.sqlite3", packs=((100, U), (500, 5 * U)))
    a = bp.create_order(7, 100, now=T0)
    b = bp.create_order(7, 500, now=T0 + 5)
    assert a["id"] != b["id"] and bp._order(a["id"])["status"] == "replaced"
    assert bp.pending_count(now=T0 + 5) == 1


def test_a_user_is_capped_at_five_orders_within_the_grace(tmp_path):
    quota._reset_for_tests(tmp_path / "q.sqlite3", packs=((100, 100), (500, 500)))
    bp._reset_for_tests(tmp_path / "q.sqlite3", packs=((100, U), (500, 5 * U)))
    for i in range(5):
        bp.create_order(7, (100, 500)[i % 2], now=T0 + i)
    with pytest.raises(RuntimeError, match="too_many"):
        bp.create_order(7, 500, now=T0 + 10)
    bp.create_order(8, 100, now=T0 + 10)  # other users are unaffected
    bp.create_order(7, 500, now=T0 + bp.LATE_GRACE + 100)  # the window slides


def test_first_poll_does_not_replay_old_history():
    old = _row("t0", 3 * U, T0 - 3600)
    assert bp.poll_once(_fetcher([old]), now=T0 + 120) == []
    assert bp.unannounced() == []


def test_pending_reviews_lists_review_rows_only():
    o = bp.create_order(7, 100, now=T0)
    bp.poll_once(_fetcher([_row("t1", o["units"], T0 + 60),
                           _row("t2", 5 * U, T0 + 61)]), now=T0 + 120)
    rows = bp.pending_reviews()
    assert [r["tx"] for r in rows] == ["t2"]
    assert rows[0]["reason"] == "unmatched" and rows[0]["amount"] == "5.0000"
    bp.credit_manually("t2", 7, 100)
    assert bp.pending_reviews() == []


def test_orders_survive_restart(tmp_path):
    bp.create_order(7, 100)
    bp._reset_for_tests(tmp_path / "q.sqlite3")
    assert bp.pending_count() == 1


def test_expired_orders_free_their_amount():
    o = bp.create_order(7, 100, now=0)
    assert o["expires"] == 20 * 60
    assert bp.pending_count(now=21 * 60) == 0


def test_unknown_pack_rejected():
    with pytest.raises(ValueError):
        bp.create_order(7, 999)


def test_amount_not_reused_within_late_grace(monkeypatch):
    first = bp.create_order(1, 100, now=0)
    old_suffix = (first["units"] - U) // 10_000
    seq = itertools.cycle([old_suffix] + [s for s in range(1, 100) if s != old_suffix])
    monkeypatch.setattr(bp, "randint", lambda a, b: next(seq))
    now = 21 * 60  # order 1 has expired
    units = [bp.create_order(u, 100, now=now)["units"] for u in range(2, 100)]
    assert first["units"] not in units
    assert len(set(units)) == 98
    # once the grace is over the amount is free again
    monkeypatch.setattr(bp, "randint", lambda a, b: old_suffix)
    assert bp.create_order(200, 100, now=25 * 3600)["units"] == first["units"]


# ---- matching and polling ---------------------------------------------------
T0 = 1_700_000_000.0


def _row(tx, units, t, **kw):
    r = {"orderType": "C2C", "transactionId": tx, "transactionTime": int(t * 1000),
         "amount": bp.fmt_units(units), "currency": "USDT",
         "payerInfo": {"binanceId": "9"}}
    r.update(kw)
    return r


def _fetcher(rows):
    def fetch(start_ms, end_ms):
        return [r for r in rows if start_ms <= r["transactionTime"] <= end_ms]
    return fetch


def _bought(user):
    return quota.status(user)["bought"]


def _cursor():
    with bp.closing(bp._connect()) as con:
        r = con.execute("SELECT v FROM binance_kv WHERE k='cursor_ms'").fetchone()
    return r[0] if r else None


def _payments():
    with bp.closing(bp._connect()) as con:
        return con.execute("SELECT COUNT(*) FROM binance_payments").fetchone()[0]


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_exact_payment_credits():
    o = bp.create_order(7, 100, now=T0)
    ev = bp.poll_once(_fetcher([_row("t1", o["units"], T0 + 60)]), now=T0 + 120)
    assert [(e["kind"], e["reason"], e["user"], e["downloads"], e["order_id"], e["tx"],
             e["amount"]) for e in ev] == [
        ("paid", "matched", 7, 100, o["id"], "t1", bp.fmt_units(o["units"]))]
    assert _bought(7) == 100
    assert bp._order(o["id"])["status"] == "paid"


def test_same_tx_twice_credits_once():
    o = bp.create_order(7, 100, now=T0)
    f = _fetcher([_row("t1", o["units"], T0 + 60)])
    assert len(bp.poll_once(f, now=T0 + 120)) == 1
    assert bp.poll_once(f, now=T0 + 180) == []
    assert _bought(7) == 100


def test_second_transfer_same_amount_goes_to_review():
    o = bp.create_order(7, 100, now=T0)
    rows = [_row("t1", o["units"], T0 + 60)]
    bp.poll_once(_fetcher(rows), now=T0 + 120)
    rows.append(_row("t2", o["units"], T0 + 130))
    ev = bp.poll_once(_fetcher(rows), now=T0 + 140)
    assert [(e["kind"], e["reason"], e["tx"]) for e in ev] == [
        ("review", "already_paid", "t2")]
    assert _bought(7) == 100


def test_ignores_outgoing_and_non_c2c():
    o = bp.create_order(7, 100, now=T0)
    rows = [_row("t1", o["units"], T0 + 60, amount="-" + bp.fmt_units(o["units"])),
            _row("t2", o["units"], T0 + 61, orderType="PAY")]
    assert bp.poll_once(_fetcher(rows), now=T0 + 120) == []
    assert _payments() == 0
    assert _bought(7) == 0


def test_wrong_amount_goes_to_review():
    bp.create_order(7, 100, now=T0)
    ev = bp.poll_once(_fetcher([_row("t1", U, T0 + 60)]), now=T0 + 120)
    assert [(e["kind"], e["reason"], e["user"], e["amount"]) for e in ev] == [
        ("review", "unmatched", None, "1.0000")]
    assert _bought(7) == 0


def test_late_payment_goes_to_review():
    o = bp.create_order(7, 100, now=T0)
    late = o["expires"] + 3600
    ev = bp.poll_once(_fetcher([_row("t1", o["units"], late)]), now=late + 10)
    assert [(e["kind"], e["reason"], e["user"]) for e in ev] == [("review", "late", 7)]
    assert _bought(7) == 0
    assert bp._order(o["id"])["status"] == "review"


def test_payment_before_order_is_unmatched():
    o = bp.create_order(7, 100, now=T0)
    ev = bp.poll_once(_fetcher([_row("t1", o["units"], T0 - 5)]), now=T0 + 120)
    assert ev[0]["reason"] == "unmatched"


def test_payment_after_grace_is_unmatched():
    o = bp.create_order(7, 100, now=T0)
    t = o["expires"] + bp.LATE_GRACE + 5
    ev = bp.poll_once(_fetcher([_row("t1", o["units"], t)]), now=t + 1)
    assert ev[0]["reason"] == "unmatched"


def test_expired_status_but_in_window_still_credits():
    o = bp.create_order(7, 100, now=T0)
    ev = bp.poll_once(_fetcher([_row("t1", o["units"], o["expires"] - 1)]),
                      now=o["expires"] + 500)
    assert ev[0]["kind"] == "paid" and _bought(7) == 100


def test_full_page_is_bisected():
    rows = [_row(f"t{i}", U + 1, T0 + i) for i in range(150)]
    calls = []

    def fetch(s, e):
        calls.append((s, e))
        return [r for r in rows if s <= r["transactionTime"] <= e][:100]
    ev = bp.poll_once(fetch, now=T0 + 200)
    assert sorted(e["tx"] for e in ev) == sorted(r["transactionId"] for r in rows)
    assert len(calls) > 1


def test_binance_error_keeps_cursor():
    o = bp.create_order(7, 100, now=T0)
    bp.poll_once(_fetcher([_row("t1", o["units"], T0 + 60)]), now=T0 + 120)
    before = _cursor()
    assert before == str(int((T0 + 60) * 1000))

    def boom(s, e):
        raise bp.BinanceError("down")
    with pytest.raises(bp.BinanceError):
        bp.poll_once(boom, now=T0 + 500)
    assert _cursor() == before


def test_not_saved_keeps_cursor_and_payment(monkeypatch):
    o = bp.create_order(7, 100, now=T0)
    rows = [_row("t1", o["units"], T0 + 60)]

    def nope(*a, **k):
        raise quota.NotSaved("disk")
    with monkeypatch.context() as m:
        m.setattr(quota, "add_pack", nope)
        with pytest.raises(quota.NotSaved):
            bp.poll_once(_fetcher(rows), now=T0 + 120)
    assert _cursor() is None and _payments() == 0
    ev = bp.poll_once(_fetcher(rows), now=T0 + 130)
    assert ev[0]["kind"] == "paid" and _bought(7) == 100


def test_restart_mid_order_still_credits(tmp_path):
    o = bp.create_order(7, 100, now=T0)
    bp._reset_for_tests(tmp_path / "q.sqlite3")
    ev = bp.poll_once(_fetcher([_row("t1", o["units"], T0 + 60)]), now=T0 + 120)
    assert ev[0]["kind"] == "paid"


def test_needs_poll():
    assert bp.needs_poll(now=T0) is False
    o = bp.create_order(7, 100, now=T0)
    assert bp.needs_poll(now=T0 + 10) is True
    assert bp.needs_poll(now=o["expires"] + 3600) is True  # expired, unpaid, in grace
    assert bp.needs_poll(now=o["expires"] + bp.LATE_GRACE + 1) is False
    bp.poll_once(_fetcher([_row("t1", o["units"], T0 + 60)]), now=T0 + 120)
    assert bp.needs_poll(now=T0 + 130) is False  # paid


def test_credit_manually():
    o = bp.create_order(7, 100, now=T0)
    late = o["expires"] + 3600
    bp.poll_once(_fetcher([_row("t1", o["units"], late)]), now=late + 10)
    st = bp.credit_manually("t1", 8, 100)
    assert st["bought"] == 100 and _bought(8) == 100
    with pytest.raises(ValueError):
        bp.credit_manually("t1", 8, 100)
    with pytest.raises(KeyError):
        bp.credit_manually("nope", 8, 100)
    assert _bought(7) == 0


def test_signature(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=None):
        seen["req"], seen["timeout"] = req, timeout
        return _Resp(json.dumps({"code": "000000", "success": True,
                                 "data": [{"transactionId": "x"}]}).encode())
    monkeypatch.setattr(bp.urllib.request, "urlopen", fake_urlopen)
    assert bp.fetch_transactions(1000, 2000) == [{"transactionId": "x"}]
    req = seen["req"]
    base, _, qs = req.full_url.partition("?")
    assert base == "https://api.binance.com/sapi/v1/pay/transactions"
    unsigned, _, sig = qs.rpartition("&signature=")
    assert sig == hmac.new(b"s", unsigned.encode(), hashlib.sha256).hexdigest()
    q = dict(urllib.parse.parse_qsl(unsigned))
    assert (q["startTime"], q["endTime"], q["limit"], q["recvWindow"]) == (
        "1000", "2000", "100", "10000") and "timestamp" in q
    assert req.get_header("X-mbx-apikey") == "k"
    assert seen["timeout"] == 15


@pytest.mark.parametrize("body", [b"not json", b'{"success": false, "msg": "x"}', b"[1]"])
def test_fetch_bad_response_raises(monkeypatch, body):
    monkeypatch.setattr(bp.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp(body))
    with pytest.raises(bp.BinanceError):
        bp.fetch_transactions(1, 2)


# ---- review follow-ups -------------------------------------------------------
def test_incoming_non_usdt_is_surfaced_not_credited():
    o = bp.create_order(7, 100, now=T0)
    rows = [_row("t1", o["units"], T0 + 60, currency="BUSD"),
            _row("t2", o["units"], T0 + 61, amount="1.123456789")]
    ev = bp.poll_once(_fetcher(rows), now=T0 + 120)
    assert sorted((e["kind"], e["reason"], e["tx"], e["user"]) for e in ev) == [
        ("review", "unsupported", "t1", None), ("review", "unsupported", "t2", None)]
    assert _payments() == 2 and _bought(7) == 0
    assert bp._order(o["id"])["status"] == "pending"
    assert bp.poll_once(_fetcher(rows), now=T0 + 130) == []


def test_dense_second_fails_closed():
    rows = [_row(f"t{i}", U + 1, T0 + 5) for i in range(100)]
    with pytest.raises(bp.BinanceError):
        bp.poll_once(_fetcher(rows), now=T0 + 200)
    assert _payments() == 0 and _cursor() is None


@pytest.mark.parametrize("exc", [http.client.IncompleteRead(b"x"),
                                 http.client.RemoteDisconnected("bye")])
def test_http_client_errors_become_binance_error(monkeypatch, exc):
    def boom(req, timeout=None):
        raise exc
    monkeypatch.setattr(bp.urllib.request, "urlopen", boom)
    with pytest.raises(bp.BinanceError):
        bp.fetch_transactions(1, 2)


def test_http_error_message_carries_binance_code(monkeypatch):
    body = json.dumps({"code": -2015, "msg": "Invalid API-key, IP, or permissions"})

    def boom(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 400, "Bad", {}, io.BytesIO(body.encode()))
    monkeypatch.setattr(bp.urllib.request, "urlopen", boom)
    with pytest.raises(bp.BinanceError) as ei:
        bp.fetch_transactions(1, 2)
    assert str(ei.value) == "http 400: -2015 Invalid API-key, IP, or permissions"


def test_http_error_message_truncated(monkeypatch):
    def boom(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "x", {}, io.BytesIO(b"z" * 5000))
    monkeypatch.setattr(bp.urllib.request, "urlopen", boom)
    with pytest.raises(bp.BinanceError) as ei:
        bp.fetch_transactions(1, 2)
    assert len(str(ei.value)) <= 200


def test_credit_manually_refuses_other_account():
    quota.add_pack(5, 5, charge_id="binance:t1", stars=0, downloads=100)
    o = bp.create_order(7, 100, now=T0)
    late = o["expires"] + 3600
    bp.poll_once(_fetcher([_row("t1", o["units"], late)]), now=late + 10)
    # simulate a crash window: charge exists for account 5 though payment is in review
    with pytest.raises(ValueError, match="already credited to 5"):
        bp.credit_manually("t1", 8, 100)
    assert _bought(8) == 0 and _bought(5) == 100
    with bp.closing(bp._connect()) as con:
        assert con.execute("SELECT outcome FROM binance_payments").fetchone()[0] == "review"


def test_unannounced_lists_payments_until_marked():
    o = bp.create_order(7, 100, now=T0)
    bp.poll_once(_fetcher([_row("t1", o["units"], T0 + 60),
                           _row("t2", 5 * U, T0 + 61)]), now=T0 + 120)
    ev = bp.unannounced()
    assert [(e["kind"], e["tx"], e["reason"], e["user"], e["downloads"]) for e in ev] == [
        ("paid", "t1", "matched", 7, 100), ("review", "t2", "unmatched", None, None)]
    assert ev[1]["amount"] == "5.0000"
    bp.mark_announced("t1")
    assert [e["tx"] for e in bp.unannounced()] == ["t2"]


def test_manual_credit_is_not_announced():
    bp.poll_once(_fetcher([_row("t2", 5 * U, T0 + 61)]), now=T0 + 120)
    bp.credit_manually("t2", 7, 100)
    assert bp.unannounced() == []


def test_old_payments_table_gets_the_new_columns(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE binance_payments (transaction_id TEXT PRIMARY KEY, units INTEGER "
                "NOT NULL, currency TEXT, tx_time REAL, payer TEXT, outcome TEXT, "
                "order_id TEXT, raw TEXT)")
    con.commit()
    con.close()
    bp._reset_for_tests(path)
    quota._reset_for_tests(path, packs=((100, 100),))
    assert bp.unannounced() == []
