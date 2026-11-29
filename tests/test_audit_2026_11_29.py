"""Bug and security audit of 2026-11-29: one regression test (or a few) per finding."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# L5 ------------------------------------------------ health bind default
class TestHealthBind:
    def test_defaults_to_loopback(self, monkeypatch):
        monkeypatch.delenv("HEALTH_BIND", raising=False)
        health = _load_script("health_bind_default", "scripts/bot_health_server.py")
        assert health.HOST == "127.0.0.1"

    def test_env_override_still_wins(self, monkeypatch):
        monkeypatch.setenv("HEALTH_BIND", "172.18.0.1")
        health = _load_script("health_bind_env", "scripts/bot_health_server.py")
        assert health.HOST == "172.18.0.1"


# M2 ---------------------------------------- removed chats hold their slot
class TestRemovedChatHoldsSlot:
    @pytest.fixture(autouse=True)
    def ledger(self, tmp_path, monkeypatch):
        from bot.services import quota

        quota._reset_for_tests(tmp_path / "q.sqlite3", enabled=True)
        monkeypatch.setattr(quota, "ADMIN_IDS", {1})
        yield quota
        quota.flush()
        quota._reset_for_tests(tmp_path / "unused.sqlite3", enabled=False)

    def test_rotating_channels_gets_no_fresh_slot_within_the_window(self, ledger):
        import time

        now = time.time()
        for i, chat in enumerate((-1001, -1002, -1003)):
            ledger.chat_added(chat, 42, at=now - 100 + i)
        ledger.chat_removed(-1001, at=now - 10)  # just removed
        ledger.chat_added(-1004, 42, at=now)
        assert not ledger.can_download(-1004), "a removed chat still holds its slot"

    def test_slot_is_released_after_the_window(self, ledger):
        import time

        now = time.time()
        for i, chat in enumerate((-1001, -1002, -1003)):
            ledger.chat_added(chat, 42, at=now - 30 * 86400 + i)
        ledger.chat_removed(-1001, at=now - 8 * 86400)  # removed 8 days ago
        ledger.chat_added(-1004, 42, at=now)
        assert ledger.can_download(-1004)

    def test_zero_days_keeps_the_old_behaviour(self, ledger, monkeypatch):
        import time

        monkeypatch.setattr(ledger, "FREE_CHAT_RELEASE_DAYS", 0)
        now = time.time()
        for i, chat in enumerate((-1001, -1002, -1003)):
            ledger.chat_added(chat, 42, at=now - 100 + i)
        ledger.chat_removed(-1001, at=now - 10)
        ledger.chat_added(-1004, 42, at=now)
        assert ledger.can_download(-1004)

    def test_refusal_does_not_promise_a_free_slot_on_removal(self, ledger):
        import bot.handlers.premium as prem

        for chat in (-1001, -1002, -1003, -1004):
            ledger.chat_added(chat, 42)
        text, _ = prem.refusal(-1004, user_id=None, private=False, bot_username="b")
        assert "already has 3 free chats" in text
        assert "Remove me from one of them" not in text
        assert "7 days" in text


# Binance review DM -------------------------------- the real currency is shown
class TestBinanceReviewCurrency:
    async def test_review_dm_shows_the_payment_currency(self, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import bot.handlers.binance as bh
        import bot.handlers.premium as prem

        monkeypatch.setattr(prem, "ADMIN_IDS", {1})
        ctx = SimpleNamespace(bot=AsyncMock())
        ev = {"kind": "review", "tx": "T1", "amount": "5.00", "reason": "unsupported",
              "payer": "", "user": None, "downloads": None, "units": 500000000,
              "currency": "BUSD"}
        assert await bh._announce(ctx, ev)
        text = ctx.bot.send_message.await_args.args[1]
        assert "Amount: 5.00 BUSD" in text and "USDT" not in text

    async def test_paid_dm_still_says_usdt(self, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import bot.handlers.binance as bh
        import bot.handlers.premium as prem

        monkeypatch.setattr(prem, "ADMIN_IDS", {1})
        ctx = SimpleNamespace(bot=AsyncMock())
        ev = {"kind": "paid", "tx": "T2", "amount": "1.0001", "reason": "matched",
              "payer": "", "user": 42, "downloads": 100, "units": 100010000,
              "currency": "USDT"}
        assert await bh._announce(ctx, ev)
        admin = [c.args[1] for c in ctx.bot.send_message.await_args_list if c.args[0] == 1]
        assert any("paid 1.0001 USDT" in t for t in admin)
