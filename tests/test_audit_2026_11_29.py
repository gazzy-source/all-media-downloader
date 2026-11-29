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
