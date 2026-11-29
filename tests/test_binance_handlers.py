"""Binance Pay Telegram wiring: buttons, polling job, /binanceok, refunds."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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
    with bp._connect() as con:
        units = con.execute("SELECT units FROM binance_orders").fetchone()[0]
    assert "exactly" in text and "PAYID-1" in text and bp.fmt_units(units) in text


async def test_button_refused_in_groups():
    upd, msg = _cb("bnb:100", chat_type="supergroup")
    await bh.handle_callback(upd, _ctx())
    assert "private" in msg.reply_text.await_args.args[0]
    with bp._connect() as con:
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


async def test_poll_job_notifies_buyer_and_admins(monkeypatch):
    events = [
        {"kind": "paid", "user": BUYER, "downloads": 100, "order_id": "o", "tx": "t1",
         "amount": "1.0037", "reason": "matched"},
        {"kind": "review", "user": None, "downloads": None, "order_id": None, "tx": "t2",
         "amount": "9.5", "reason": "unmatched", "payer": "777"},
    ]
    monkeypatch.setattr(bp, "needs_poll", lambda *a, **k: True)
    monkeypatch.setattr(bp, "poll_once", lambda *a, **k: events)
    ctx = _ctx()
    await bh.poll_job(ctx)
    assert any("✅" in t for t in _sent(ctx, BUYER))
    assert len(_sent(ctx, BUYER)) == 1
    admin = "\n".join(_sent(ctx, OWNER))
    assert "t1" in admin and "t2" in admin and "9.5" in admin and "unmatched" in admin
    assert "/binanceok t2" in admin and "777" in admin


async def test_poll_job_error_alerts_at_most_hourly(monkeypatch):
    def boom(*a, **k):
        raise bp.BinanceError("http 401")

    monkeypatch.setattr(bp, "needs_poll", lambda *a, **k: True)
    monkeypatch.setattr(bp, "poll_once", boom)
    ctx = _ctx()
    await bh.poll_job(ctx)
    await bh.poll_job(ctx)
    assert len(_sent(ctx, OWNER)) == 1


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
    ctx.args = ["t9", str(BUYER)]
    stranger = SimpleNamespace(effective_message=_msg(), effective_user=SimpleNamespace(id=5))
    await bh.cmd_binanceok(stranger, ctx)
    assert not credit and not stranger.effective_message.reply_text.await_count
    admin = SimpleNamespace(effective_message=_msg(), effective_user=SimpleNamespace(id=OWNER))
    await bh.cmd_binanceok(admin, ctx)
    assert credit == [("t9", BUYER, 100)]
    assert "✅" in admin.effective_message.reply_text.await_args.args[0]
