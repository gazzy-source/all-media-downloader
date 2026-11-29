"""Binance Pay Telegram wiring: buttons, polling job, /binanceok, refunds."""

from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot import config
import bot.handlers.binance as bh
import bot.handlers.premium as prem
from bot.services import binance_pay as bp
from bot.services import quota

OWNER, BUYER = 1, 42


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    quota._reset_for_tests(tmp_path / "q.sqlite3", packs=((100, 100),))
    bp._reset_for_tests(tmp_path / "q.sqlite3", pay_id="PAYID-1")
    monkeypatch.setattr(prem, "ADMIN_IDS", {OWNER})
    monkeypatch.setattr(bh, "_last_alert", float("-inf"))
    yield
    quota.flush()
    quota._reset_for_tests(tmp_path / "unused.sqlite3", enabled=False)
    bp._reset_for_tests(tmp_path / "unused.sqlite3", pay_id="", key="", secret="")


def _msg():
    return SimpleNamespace(reply_text=AsyncMock())


def _cb(data, chat_type="private"):
    msg = _msg()
    query = SimpleNamespace(data=data, message=msg, answer=AsyncMock())
    return SimpleNamespace(
        callback_query=query, effective_user=SimpleNamespace(id=BUYER),
        effective_chat=SimpleNamespace(type=chat_type, id=BUYER),
        effective_message=msg), msg


def _ctx():
    return SimpleNamespace(bot=AsyncMock(), args=[])


def _sent(ctx, to):
    return [c.args[1] for c in ctx.bot.send_message.await_args_list if c.args[0] == to]


async def test_button_sends_exact_amount():
    upd, msg = _cb("bnb:100")
    await bh.handle_callback(upd, _ctx())
    text = msg.reply_text.await_args.args[0]
    with closing(bp._connect()) as con:
        units = con.execute("SELECT units FROM binance_orders").fetchone()[0]
    assert text == (
        "💳 <b>Pay with Binance</b>\n\nSend <b>exactly</b> "
        f"<code>{bp.fmt_units(units)}</code> USDT to Binance Pay ID <code>PAYID-1</code>.\n\n"
        f"Valid for {config.BINANCE_ORDER_TTL_MIN} minutes. Downloads are added "
        "automatically within about a minute.\n"
        "<i>Any other amount needs a manual check by the owner.</i>")


async def test_button_refused_in_groups():
    upd, msg = _cb("bnb:100", chat_type="supergroup")
    await bh.handle_callback(upd, _ctx())
    assert "private" in msg.reply_text.await_args.args[0]
    with closing(bp._connect()) as con:
        assert con.execute("SELECT COUNT(*) FROM binance_orders").fetchone()[0] == 0


def test_markup_has_binance_only_when_enabled():
    def cbs():
        return [b.callback_data for row in prem._packs_markup().inline_keyboard for b in row]

    assert any(c.startswith("bnb:") for c in cbs())
    label = prem._packs_markup().inline_keyboard[-1][0].text
    assert label.startswith("💳 100 downloads — ") and label.endswith(" USDT")
    bp._reset_for_tests(quota._PATH, pay_id="", key="", secret="")
    assert not any(c.startswith("bnb:") for c in cbs())


async def test_poll_job_skips_when_idle(monkeypatch):
    poll = AsyncMock()
    monkeypatch.setattr(bp, "needs_poll", lambda *a, **k: False)
    monkeypatch.setattr(bp, "poll_once", poll)
    await bh.poll_job(_ctx())
    poll.assert_not_called()


T0 = 1_700_000_000


def _row(tx, units, t):
    return {"orderType": "C2C", "transactionId": tx, "transactionTime": int(t * 1000),
            "amount": bp.fmt_units(units), "currency": "USDT",
            "payerInfo": {"binanceId": "777"}}


def _setup_two(monkeypatch, fail_after_first=False):
    o = bp.create_order(BUYER, 100, now=T0)
    rows = [_row("t1", o["units"], T0 + 60), _row("t2", 5 * 10**8, T0 + 61)]
    real_poll = bp.poll_once
    monkeypatch.setattr(bp, "needs_poll", lambda *a, **k: True)
    if fail_after_first:
        import sqlite3

        real = bp._handle
        calls = []

        def flaky(*a, **k):
            if calls:
                raise sqlite3.Error("disk I/O error")
            calls.append(1)
            return real(*a, **k)

        monkeypatch.setattr(bp, "_handle", flaky)
    monkeypatch.setattr(bp, "poll_once",
                        lambda *a, **k: real_poll(lambda s, e: rows, now=T0 + 120))
    return real_poll, rows


async def test_poll_job_notifies_buyer_and_admins(monkeypatch):
    _setup_two(monkeypatch)
    ctx = _ctx()
    await bh.poll_job(ctx)
    assert any("✅" in t for t in _sent(ctx, BUYER))
    assert len(_sent(ctx, BUYER)) == 1
    admin = "\n".join(_sent(ctx, OWNER))
    assert "t1" in admin and "t2" in admin and "5.0000" in admin and "unmatched" in admin
    assert "/binanceok t2" in admin and "777" in admin


async def test_events_survive_a_poll_that_fails_midway(monkeypatch):
    _setup_two(monkeypatch, fail_after_first=True)
    ctx = _ctx()
    await bh.poll_job(ctx)
    assert any("✅" in t for t in _sent(ctx, BUYER))
    admin = "\n".join(_sent(ctx, OWNER))
    assert "t1" in admin and "polling failed" in admin


async def test_events_announced_once_across_runs(monkeypatch):
    _setup_two(monkeypatch)
    ctx = _ctx()
    await bh.poll_job(ctx)
    n = ctx.bot.send_message.await_count
    await bh.poll_job(ctx)
    assert ctx.bot.send_message.await_count == n


async def test_restart_between_poll_and_announce_still_announces(monkeypatch):
    real_poll, rows = _setup_two(monkeypatch)
    real_poll(lambda s, e: rows, now=T0 + 120)  # the process "dies" before announcing
    monkeypatch.setattr(bp, "poll_once", lambda *a, **k: [])
    ctx = _ctx()
    await bh.poll_job(ctx)
    assert any("✅" in t for t in _sent(ctx, BUYER))


async def test_a_broken_chat_does_not_cause_resends(monkeypatch):
    from telegram.error import TelegramError

    _setup_two(monkeypatch)
    ctx = _ctx()
    ctx.bot.send_message.side_effect = TelegramError("blocked")
    await bh.poll_job(ctx)
    # The paid event is done; the review one stays until an admin was reached.
    assert [e["tx"] for e in bp.unannounced()] == ["t2"]
    ctx.bot.send_message.side_effect = None
    await bh.poll_job(ctx)
    assert bp.unannounced() == []
    assert "t2" in "\n".join(_sent(ctx, OWNER))


async def test_poll_job_error_alerts_at_most_hourly(monkeypatch):
    def boom(*a, **k):
        raise bp.BinanceError("http 401")

    monkeypatch.setattr(bp, "needs_poll", lambda *a, **k: True)
    monkeypatch.setattr(bp, "poll_once", boom)
    ctx = _ctx()
    await bh.poll_job(ctx)
    await bh.poll_job(ctx)
    assert len(_sent(ctx, OWNER)) == 1


async def test_poll_job_survives_a_non_binance_error(monkeypatch):
    import sqlite3

    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(bp, "needs_poll", lambda *a, **k: True)
    monkeypatch.setattr(bp, "poll_once", boom)
    ctx = _ctx()
    await bh.poll_job(ctx)  # nothing escapes
    alert = "\n".join(_sent(ctx, OWNER))
    assert "polling failed" in alert and "OperationalError" in alert and "locked" in alert


async def test_busy_and_changed_offer_replies(monkeypatch):
    def busy(*a, **k):
        raise RuntimeError("busy")

    with monkeypatch.context() as m:
        m.setattr(bp, "create_order", busy)
        upd, msg = _cb("bnb:100")
        await bh.handle_callback(upd, _ctx())
        assert "busy" in msg.reply_text.await_args.args[0]
    upd, msg = _cb("bnb:777")  # not an offered pack
    await bh.handle_callback(upd, _ctx())
    assert "changed" in msg.reply_text.await_args.args[0]


async def test_binanceok_error_replies(monkeypatch):
    def ko(tx, u, n):
        raise KeyError(tx) if tx == "nope" else ValueError("already credited")

    monkeypatch.setattr(bp, "credit_manually", ko)
    admin = SimpleNamespace(effective_message=_msg(), effective_user=SimpleNamespace(id=OWNER))
    ctx = _ctx()
    ctx.args = ["nope", "42"]
    await bh.cmd_binanceok(admin, ctx)
    assert "Unknown" in admin.effective_message.reply_text.await_args.args[0]
    ctx.args = ["t1", "42", "100"]
    await bh.cmd_binanceok(admin, ctx)
    assert "already credited" in admin.effective_message.reply_text.await_args.args[0]


async def test_binanceok_tells_admin_when_buyer_unreachable(monkeypatch):
    from telegram.error import TelegramError

    monkeypatch.setattr(bp, "credit_manually", lambda tx, u, n: quota.status(u))
    ctx = _ctx()
    ctx.bot.send_message.side_effect = TelegramError("blocked")
    ctx.args = ["t9", str(BUYER), "100"]
    admin = SimpleNamespace(effective_message=_msg(), effective_user=SimpleNamespace(id=OWNER))
    await bh.cmd_binanceok(admin, ctx)
    assert "Could not message" in admin.effective_message.reply_text.await_args.args[0]


async def test_order_reply_failure_is_swallowed():
    from telegram.error import TelegramError

    upd, msg = _cb("bnb:100")
    msg.reply_text.side_effect = TelegramError("gone")
    await bh.handle_callback(upd, _ctx())


async def test_refund_of_binance_charge_does_not_call_stars():
    quota.add_pack(BUYER, BUYER, charge_id="binance:t1", stars=0, downloads=100)
    upd = SimpleNamespace(effective_message=_msg(), effective_user=SimpleNamespace(id=OWNER))
    ctx = _ctx()
    ctx.args = [str(BUYER)]
    await prem.cmd_refund(upd, ctx)
    ctx.bot.refund_star_payment.assert_not_called()
    assert quota.last_charge(BUYER) is None
    assert "manual" in upd.effective_message.reply_text.await_args.args[0].lower()


async def test_binanceok_admin_only(monkeypatch):
    credit = []
    monkeypatch.setattr(bp, "credit_manually",
                        lambda tx, u, n: credit.append((tx, u, n)) or quota.status(u))
    ctx = _ctx()
    ctx.args = ["t9", str(BUYER), "100"]
    stranger = SimpleNamespace(effective_message=_msg(), effective_user=SimpleNamespace(id=5))
    await bh.cmd_binanceok(stranger, ctx)
    assert not credit and not stranger.effective_message.reply_text.await_count
    admin = SimpleNamespace(effective_message=_msg(), effective_user=SimpleNamespace(id=OWNER))
    await bh.cmd_binanceok(admin, ctx)
    assert credit == [("t9", BUYER, 100)]
    assert "✅" in admin.effective_message.reply_text.await_args.args[0]


async def test_too_many_orders_reply():
    for i in range(5):
        with closing(bp._connect()) as con:
            con.execute("INSERT INTO binance_orders (id, user, downloads, units, status, "
                        "created, expires) VALUES (?,?,?,?, 'expired', ?, ?)",
                        (f"o{i}", BUYER, 100, 10**8 + (i + 1) * 10**4, __import__("time").time(),
                         __import__("time").time() - 1))
    upd, msg = _cb("bnb:100")
    await bh.handle_callback(upd, _ctx())
    assert "several unpaid" in msg.reply_text.await_args.args[0]


async def test_binancepending_admin_only_and_lists_rows(monkeypatch):
    _setup_two(monkeypatch)
    await bh.poll_job(_ctx())
    ctx = _ctx()
    stranger = SimpleNamespace(effective_message=_msg(), effective_user=SimpleNamespace(id=5))
    await bh.cmd_binancepending(stranger, ctx)
    assert not stranger.effective_message.reply_text.await_count
    admin = SimpleNamespace(effective_message=_msg(), effective_user=SimpleNamespace(id=OWNER))
    await bh.cmd_binancepending(admin, ctx)
    text = admin.effective_message.reply_text.await_args.args[0]
    assert "t2" in text and "5.0000" in text and "unmatched" in text and "/binanceok" in text


async def test_binanceok_rejects_non_ascii_digits(monkeypatch):
    called = []
    monkeypatch.setattr(bp, "credit_manually", lambda *a: called.append(a))
    ctx = _ctx()
    ctx.args = ["t1", "\u0664\u0662"]  # Arabic-Indic digits
    admin = SimpleNamespace(effective_message=_msg(), effective_user=SimpleNamespace(id=OWNER))
    await bh.cmd_binanceok(admin, ctx)
    assert not called and "Usage" in admin.effective_message.reply_text.await_args.args[0]
