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


# B1 / B2 / B7 ------------------------------------------------------ inline
from tests.test_inline import InlineBot, _chosen, _result, _update  # noqa: E402

URL = "https://youtu.be/abc"


async def _coro(value):
    return value


@pytest.fixture
def inline_ctx(monkeypatch, tmp_path):
    """tests/test_inline.py's ctx fixture."""
    from types import SimpleNamespace

    import bot.handlers.inline as inl
    from bot.services import inline_cache

    inline_cache._reset_for_tests(tmp_path / "inline_cache.json")
    monkeypatch.setattr(inl, "STORAGE_CHAT_ID", None)
    monkeypatch.setattr(inl, "ADMIN_IDS", {1})
    monkeypatch.setattr(inl, "INLINE_ENABLED", True)
    monkeypatch.setattr(inl, "check_public_url", lambda url: None)
    monkeypatch.setattr(inl, "_fetch_title", lambda url: "Cool Clip")
    monkeypatch.setattr(inl, "record_download", lambda *a, **k: None)
    monkeypatch.setattr(inl.rate_limiter, "allow", lambda uid: (True, 0))
    monkeypatch.setattr(inl.inline_query_limiter, "allow", lambda uid: (True, 0))
    return SimpleNamespace(bot=InlineBot())


def _storage_msg(file_id="NEWVID"):
    from types import SimpleNamespace

    return SimpleNamespace(message_id=9, video=SimpleNamespace(file_id=file_id),
                           audio=None, document=None, photo=None, animation=None)


@pytest.fixture
def no_sleep(monkeypatch):
    import bot.handlers.inline as inl

    slept = []

    async def fake(seconds):
        slept.append(seconds)

    monkeypatch.setattr(inl, "_sleep", fake, raising=False)
    return slept


class TestInlineDeliveredDuringShutdown:
    async def test_delivered_card_is_not_rescued_as_interrupted(self, inline_ctx, monkeypatch,
                                                                tmp_path):
        import bot.handlers.download as hd
        import bot.handlers.inline as inl
        from bot.services import inline_cache, jobs

        res = _result(tmp_path)

        async def send_then_shutdown(*a, **k):
            jobs.shutdown_all()  # a deploy lands while the upload is in flight
            return _storage_msg()

        monkeypatch.setattr(jobs, "SHUTTING_DOWN", False)
        monkeypatch.setattr(inl.download_manager, "download", lambda **kw: _coro(res))
        monkeypatch.setattr(inl.download_manager, "cleanup_result_files", lambda r: None)
        monkeypatch.setattr(hd, "_send_media", send_then_shutdown)
        await inl.handle_chosen_inline_result(
            _update(chosen_inline_result=_chosen("vp:x")), inline_ctx)
        assert inline_ctx.bot.media_edits, "the file was swapped in"
        assert "IMID" not in inline_cache.drain_pending(), "delivered: nothing to rescue"

    async def test_undelivered_card_is_still_rescued(self, inline_ctx, monkeypatch):
        import bot.handlers.inline as inl
        from bot.services import inline_cache, jobs
        from bot.services.downloader import DownloadResult

        async def download_then_shutdown(**kw):
            jobs.shutdown_all()
            return DownloadResult(success=False, error="Cancelled", mode="video")

        monkeypatch.setattr(jobs, "SHUTTING_DOWN", False)
        monkeypatch.setattr(inl.download_manager, "download", download_then_shutdown)
        monkeypatch.setattr(inl.download_manager, "cleanup_result_files", lambda r: None)
        await inl.handle_chosen_inline_result(
            _update(chosen_inline_result=_chosen("vp:x")), inline_ctx)
        assert "IMID" in inline_cache.drain_pending()


class TestInlineTransientSwapErrors:
    async def test_cache_hit_flood_wait_is_retried_not_forgotten(self, inline_ctx, monkeypatch,
                                                                 no_sleep):
        import bot.handlers.inline as inl
        from bot.services import inline_cache
        from telegram.error import RetryAfter

        inline_cache.put(URL, inl._key("video"), file_id="GOOD", kind="video", title="T")
        calls = []

        async def flaky(inline_message_id=None, media=None, **kw):
            calls.append(media.media)
            if len(calls) == 1:
                raise RetryAfter(3)

        monkeypatch.setattr(inline_ctx.bot, "edit_message_media", flaky)
        monkeypatch.setattr(inl.download_manager, "download",
                            lambda **k: pytest.fail("a cache hit must not download"))
        await inl.handle_chosen_inline_result(
            _update(chosen_inline_result=_chosen("vp:x")), inline_ctx)
        assert calls == ["GOOD", "GOOD"]
        assert no_sleep and no_sleep[0] >= 3
        assert inline_cache.get(URL, inl._key("video"))["file_id"] == "GOOD"

    async def test_cache_hit_network_blip_keeps_the_shared_entry(self, inline_ctx, monkeypatch,
                                                                 no_sleep):
        import bot.handlers.inline as inl
        from bot.services import inline_cache
        from telegram.error import NetworkError

        inline_cache.put(URL, inl._key("video"), file_id="GOOD", kind="video", title="T")

        async def down(**kw):
            raise NetworkError("connection reset")

        monkeypatch.setattr(inline_ctx.bot, "edit_message_media", down)
        monkeypatch.setattr(inl.download_manager, "download",
                            lambda **k: pytest.fail("a network blip is no reason to download"))
        await inl.handle_chosen_inline_result(
            _update(chosen_inline_result=_chosen("vp:x")), inline_ctx)
        assert inline_cache.get(URL, inl._key("video"))["file_id"] == "GOOD"
        assert "refused" not in inline_ctx.bot.captions[-1]

    async def test_fresh_swap_flood_wait_is_retried_and_cached(self, inline_ctx, monkeypatch,
                                                               tmp_path, no_sleep):
        import bot.handlers.download as hd
        import bot.handlers.inline as inl
        from bot.services import inline_cache
        from telegram.error import RetryAfter

        res = _result(tmp_path)
        calls = []

        async def flaky(inline_message_id=None, media=None, **kw):
            calls.append(media.media)
            if len(calls) == 1:
                raise RetryAfter(2)

        async def send(*a, **k):
            return _storage_msg()

        monkeypatch.setattr(inline_ctx.bot, "edit_message_media", flaky)
        monkeypatch.setattr(inl.download_manager, "download", lambda **kw: _coro(res))
        monkeypatch.setattr(inl.download_manager, "cleanup_result_files", lambda r: None)
        monkeypatch.setattr(hd, "_send_media", send)
        await inl.handle_chosen_inline_result(
            _update(chosen_inline_result=_chosen("vp:x")), inline_ctx)
        assert calls == ["NEWVID", "NEWVID"]
        assert inline_cache.get(URL, inl._key("video"))["file_id"] == "NEWVID"
        assert not any("refused" in (c or "") for c in inline_ctx.bot.captions)

    async def test_fresh_swap_that_keeps_failing_still_caches_the_file(
            self, inline_ctx, monkeypatch, tmp_path, no_sleep):
        import bot.handlers.download as hd
        import bot.handlers.inline as inl
        from bot.services import inline_cache
        from telegram.error import NetworkError

        res = _result(tmp_path)

        async def down(**kw):
            raise NetworkError("Bad Gateway")

        async def send(*a, **k):
            return _storage_msg()

        monkeypatch.setattr(inline_ctx.bot, "edit_message_media", down)
        monkeypatch.setattr(inl.download_manager, "download", lambda **kw: _coro(res))
        monkeypatch.setattr(inl.download_manager, "cleanup_result_files", lambda r: None)
        monkeypatch.setattr(hd, "_send_media", send)
        await inl.handle_chosen_inline_result(
            _update(chosen_inline_result=_chosen("vp:x")), inline_ctx)
        # Telegram accepted the upload itself: the next try is instant.
        assert inline_cache.get(URL, inl._key("video"))["file_id"] == "NEWVID"
        assert "refused" not in inline_ctx.bot.captions[-1]

    async def test_a_real_refusal_still_forgets_the_entry(self, inline_ctx, monkeypatch,
                                                          no_sleep):
        import bot.handlers.inline as inl
        from bot.services import inline_cache
        from bot.services.downloader import DownloadResult
        from telegram.error import BadRequest

        inline_cache.put(URL, inl._key("video"), file_id="STALE", kind="video", title="T")

        async def reject(**kw):
            raise BadRequest("Wrong file identifier/http url specified")

        monkeypatch.setattr(inline_ctx.bot, "edit_message_media", reject)
        monkeypatch.setattr(inl.download_manager, "download",
                            lambda **k: _coro(DownloadResult(success=False, error="x",
                                                             mode="video")))
        await inl.handle_chosen_inline_result(
            _update(chosen_inline_result=_chosen("vp:x")), inline_ctx)
        assert inline_cache.get(URL, inl._key("video")) is None


class TestInlinePublicCheckTimeout:
    async def test_a_busy_pool_is_not_a_private_link(self, monkeypatch):
        import threading

        import bot.handlers.inline as inl

        busy = threading.Event()

        def stuck_in_the_pool(url):
            busy.wait(10)

        monkeypatch.setattr(inl, "check_public_url", stuck_in_the_pool)
        monkeypatch.setattr(inl, "_PUBLIC_CHECK_TIMEOUT", 0.05, raising=False)
        try:
            assert await inl._is_public("https://youtu.be/abc") is True
        finally:
            busy.set()

    async def test_a_private_link_is_still_refused(self, monkeypatch):
        import bot.handlers.inline as inl
        from bot.utils.safe_fetch import UnsafeURLError

        def bad(url):
            raise UnsafeURLError("private")

        monkeypatch.setattr(inl, "check_public_url", bad)
        assert await inl._is_public("http://127.0.0.1/") is False


# B4 / B5 / B10 / B11 / B12 / B1 (DM) ------------------------------ download.py
from tests.conftest import FakeCallbackQuery, FakeChat, FakeMessage  # noqa: E402


def _video_result(tmp_path, name="clip.mp4"):
    from bot.services.downloader import DownloadResult

    f = tmp_path / name
    f.write_bytes(b"v" * 2048)
    return DownloadResult(success=True, files=[f], primary=f, title="Clip", mode="video",
                          quality="720", file_size=2048, is_video=True)


class TestPermanentErrorsDoNotReupload:
    @pytest.mark.parametrize("kind", ["video", "image"])
    async def test_forbidden_is_not_retried_as_a_document(self, tmp_path, kind):
        from types import SimpleNamespace

        import bot.handlers.download as hd
        from bot.services.downloader import DownloadResult
        from telegram.error import Forbidden

        f = tmp_path / "x.bin"
        f.write_bytes(b"z" * 100)
        res = DownloadResult(success=True, files=[f], primary=f, title="T",
                             is_video=kind == "video", is_image=kind == "image")
        calls = []

        class Bot:
            async def send_chat_action(self, *a, **k):
                return True

            async def send_video(self, chat_id, **kw):
                calls.append("video")
                raise Forbidden("Forbidden: bot was blocked by the user")

            async def send_photo(self, chat_id, **kw):
                calls.append("photo")
                raise Forbidden("Forbidden: bot was blocked by the user")

            async def send_document(self, chat_id, **kw):
                calls.append("document")
                return SimpleNamespace()

        with pytest.raises(Forbidden):
            await hd._send_media_once(SimpleNamespace(bot=Bot()), 1, f, res, "", f.name)
        assert calls == ["video" if kind == "video" else "photo"]

    async def test_chat_migrated_is_not_retried_as_a_document(self, tmp_path):
        from types import SimpleNamespace

        import bot.handlers.download as hd
        from telegram.error import ChatMigrated

        res = _video_result(tmp_path)
        calls = []

        class Bot:
            async def send_chat_action(self, *a, **k):
                return True

            async def send_video(self, chat_id, **kw):
                calls.append("video")
                raise ChatMigrated(-100999)

            async def send_document(self, chat_id, **kw):
                calls.append("document")

        with pytest.raises(ChatMigrated):
            await hd._send_media_once(SimpleNamespace(bot=Bot()), 1, res.primary, res, "",
                                      res.primary.name)
        assert calls == ["video"]


class TestLastFloodWaitDoesNotSleep:
    async def test_final_retry_after_fails_at_once(self, tmp_path, monkeypatch):
        import bot.handlers.download as hd
        from telegram.error import RetryAfter

        res = _video_result(tmp_path)
        slept = []

        async def no_sleep(s):
            slept.append(s)

        async def flood(*a, **k):
            raise RetryAfter(30)

        monkeypatch.setattr(hd, "_sleep", no_sleep)
        monkeypatch.setattr(hd, "_send_media_once", flood)
        with pytest.raises(RetryAfter):
            await hd._send_media_attempts(None, 1, res.primary, res, "", "x.mp4", None, 2,
                                          silent=False, thread_id=None)
        assert slept == [31], "waited between attempts only, not after the last one"


class TestLinkOnlyPost:
    @pytest.mark.parametrize("text", [
        "www.youtube.com/watch?v=abcdefghijk",
        "youtube.com/watch?v=abcdefghijk",
        "https://youtu.be/abcdefghijk.",
        "https://youtu.be/abcdefghijk!",
        "https://youtu.be/a https://youtu.be/b.",
    ])
    def test_bare_and_punctuated_links_are_link_only(self, text):
        import bot.handlers.download as hd

        assert hd._is_link_only_post(FakeMessage(text=text, message_id=5))

    @pytest.mark.parametrize("text", [
        "Great talk: https://youtu.be/abcdefghijk",
        "watch www.youtube.com/watch?v=abcdefghijk now",
        # extract_urls() reads only the scheme link here: the bare one is text
        "https://youtu.be/aaaaaaaaaaa youtube.com/watch?v=bbbbbbbbbbb",
    ])
    def test_commentary_is_kept(self, text):
        import bot.handlers.download as hd

        assert not hd._is_link_only_post(FakeMessage(text=text, message_id=5))


class _ChannelFlow:
    @pytest.fixture
    def chan(self, fx, monkeypatch, tmp_path):
        from types import SimpleNamespace

        import bot.handlers.download as hd

        outcomes = []

        async def fake_download(**kw):
            return _video_result(tmp_path, f"c{len(outcomes)}.mp4")

        async def send(*a, **k):
            out = outcomes.pop(0) if outcomes else None
            if out == "unconfirmed":
                return hd._DELIVERED_UNCONFIRMED
            return SimpleNamespace(message_id=9, video=SimpleNamespace(file_id="V"),
                                   audio=None, document=None, photo=None, animation=None)

        async def public(*a, **k):
            return False

        monkeypatch.setattr(hd.download_manager, "download", fake_download)
        monkeypatch.setattr(hd.download_manager, "cleanup_result_files", lambda r: None)
        monkeypatch.setattr(hd, "_send_media", send)
        monkeypatch.setattr(hd, "record_download", lambda *a, **k: None)
        monkeypatch.setattr(hd.inline_cache, "get", lambda url, key: None)
        monkeypatch.setattr(hd.inline_cache, "put", lambda *a, **k: None)
        monkeypatch.setattr(hd, "_refuse_private_url", public)
        monkeypatch.setattr(hd.rate_limiter, "allow", lambda uid: (True, 0))
        monkeypatch.setattr(hd, "CHANNEL_REPLACE_LINK", True)
        return outcomes

    @staticmethod
    def _post(fx, text):
        from types import SimpleNamespace

        fx.chat.type, fx.chat.id = "channel", -100300
        msg = fx.msg(text)
        msg.sender_chat = SimpleNamespace(id=-100300)
        upd = fx.update(msg)
        msg.from_user = None
        upd.effective_user = None
        return upd, msg


class TestMultiLinkUnconfirmed(_ChannelFlow):
    async def test_unconfirmed_upload_keeps_the_channel_post(self, fx, chan):
        import bot.handlers.download as hd

        chan[:] = ["sent", "unconfirmed"]
        upd, msg = self._post(fx, "https://youtu.be/aaaaaaaaaaa https://youtu.be/bbbbbbbbbbb")
        await hd.handle_message(upd, fx.ctx)
        assert (-100300, msg.message_id) not in fx.ctx.bot.deletes

    async def test_confirmed_uploads_replace_the_channel_post(self, fx, chan):
        import bot.handlers.download as hd

        chan[:] = ["sent", "sent"]
        upd, msg = self._post(fx, "https://youtu.be/aaaaaaaaaaa https://youtu.be/bbbbbbbbbbb")
        await hd.handle_message(upd, fx.ctx)
        assert (-100300, msg.message_id) in fx.ctx.bot.deletes


class TestDmDeliveredDuringShutdown:
    async def test_wizard_delivery_drops_the_inflight_marker(self, fx, monkeypatch, tmp_path):
        import bot.handlers.download as hd
        from bot.services import inflight, jobs
        from bot.services.session import DownloadSession

        monkeypatch.setattr(inflight, "_PATH", tmp_path / "inflight.json")
        monkeypatch.setattr(jobs, "SHUTTING_DOWN", False)
        res = _video_result(tmp_path)

        async def fake_download(**kw):
            return res

        async def send_then_shutdown(*a, **k):
            jobs.shutdown_all()
            from types import SimpleNamespace
            return SimpleNamespace(message_id=9, video=SimpleNamespace(file_id="V"),
                                   audio=None, document=None, photo=None, animation=None)

        monkeypatch.setattr(hd.download_manager, "download", fake_download)
        monkeypatch.setattr(hd.download_manager, "cleanup_result_files", lambda r: None)
        monkeypatch.setattr(hd, "_send_media", send_then_shutdown)
        monkeypatch.setattr(hd, "record_download", lambda *a, **k: None)
        monkeypatch.setattr(hd.inline_cache, "get", lambda url, key: None)
        s = DownloadSession(session_id="sD", user_id=42, chat_id=100,
                            url="https://youtu.be/x", title="V", platform="YouTube",
                            mode="video", quality="720")
        q = FakeCallbackQuery(data="go:sD")
        q.message = FakeMessage(chat=FakeChat(id=100), message_id=321)
        await hd.execute_download(q, fx.ctx, s)
        assert {"chat_id": 100, "message_id": 321} not in inflight.drain()


class TestWizardForumTopic:
    async def test_files_and_errors_go_to_the_topic(self, fx, monkeypatch, tmp_path):
        import bot.handlers.download as hd
        from bot.services.session import DownloadSession

        res = _video_result(tmp_path)
        seen = []

        async def fake_download(**kw):
            return res

        async def send(context, chat_id, path, result, caption, reply_markup=None, **kw):
            seen.append(kw.get("thread_id"))
            from types import SimpleNamespace
            return SimpleNamespace(message_id=9, video=SimpleNamespace(file_id="V"),
                                   audio=None, document=None, photo=None, animation=None)

        monkeypatch.setattr(hd.download_manager, "download", fake_download)
        monkeypatch.setattr(hd.download_manager, "cleanup_result_files", lambda r: None)
        monkeypatch.setattr(hd, "_send_media", send)
        monkeypatch.setattr(hd, "record_download", lambda *a, **k: None)
        monkeypatch.setattr(hd.inline_cache, "get", lambda url, key: None)
        s = DownloadSession(session_id="sT", user_id=42, chat_id=-100200,
                            url="https://youtu.be/x", title="V", platform="YouTube",
                            mode="video", quality="720", thread_id=77)
        q = FakeCallbackQuery(data="go:sT")
        q.message = FakeMessage(chat=FakeChat(id=-100200, type="supergroup"), message_id=5)
        await hd.execute_download(q, fx.ctx, s)
        assert seen == [77]

    async def test_cached_send_goes_to_the_topic(self, fx, monkeypatch):
        import bot.handlers.download as hd
        from bot.services.session import DownloadSession

        monkeypatch.setattr(hd.inline_cache, "get",
                            lambda url, key: {"kind": "video", "file_id": "F", "title": "V"})
        monkeypatch.setattr(hd, "record_download", lambda *a, **k: None)
        s = DownloadSession(session_id="sC", user_id=42, chat_id=-100200,
                            url="https://youtu.be/x", title="V", platform="YouTube",
                            mode="video", quality="720", thread_id=77)
        q = FakeCallbackQuery(data="go:sC")
        q.message = FakeMessage(chat=FakeChat(id=-100200, type="supergroup"), message_id=5)
        await hd.execute_download(q, fx.ctx, s)
        sends = [kw for name, _, kw in fx.ctx.bot.sent if name == "send_video"]
        assert sends and sends[0].get("message_thread_id") == 77

    async def test_start_url_flow_records_the_topic(self, fx, monkeypatch):
        import bot.handlers.download as hd
        from bot.services.downloader import MediaInfo
        from bot.services.session import sessions

        info = MediaInfo(url="u", title="My Video", platform="YouTube",
                         has_video=True, has_audio=True, available_heights=[720])

        async def fake_extract(url):
            return info

        async def public(*a, **k):
            return False

        monkeypatch.setattr(hd.download_manager, "extract_info", fake_extract)
        monkeypatch.setattr(hd, "_refuse_private_url", public)
        monkeypatch.setattr(hd.rate_limiter, "allow", lambda uid: (True, 0))
        monkeypatch.setattr(hd, "AUTO_DOWNLOAD_GROUPS", False)
        fx.chat.type, fx.chat.id = "supergroup", -100200
        msg = fx.msg("https://youtu.be/x")
        msg.is_topic_message, msg.message_thread_id = True, 77
        await hd.start_url_flow(fx.update(msg), fx.ctx, "https://youtu.be/x")
        assert sessions.get_for_user(42).thread_id == 77


# B8 ----------------------------------------- blocking disk work off the loop
class TestDiskWorkOffTheLoop:
    async def test_temp_sweep_runs_off_the_loop(self, monkeypatch):
        import threading
        from types import SimpleNamespace

        import bot.main as main

        where = []
        monkeypatch.setattr(main, "_sweep_temp_files",
                            lambda: (where.append(threading.current_thread()), 0)[1],
                            raising=False)
        await main.cleanup_job(SimpleNamespace())
        assert where and where[0] is not threading.main_thread()

    async def test_settings_tap_saves_off_the_loop(self, monkeypatch):
        import threading
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        import bot.handlers.start as st

        where = []

        def set_pref(uid, key, value):
            where.append(threading.current_thread())
            return True

        monkeypatch.setattr(st.user_prefs, "set_pref", set_pref)
        monkeypatch.setattr(st, "_settings_text", lambda uid: "s")
        monkeypatch.setattr(st, "settings_keyboard", lambda prefs: None)
        q = SimpleNamespace(data="pref:mode:video", edit_message_text=AsyncMock())
        upd = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=42))
        await st.handle_pref_callback(upd, SimpleNamespace())
        assert where and where[0] is not threading.main_thread()

    def test_inflight_count_needs_no_disk_read(self, tmp_path, monkeypatch):
        from bot.services import inflight

        monkeypatch.setattr(inflight, "_PATH", tmp_path / "inflight.json")
        inflight.add(1, 2)
        inflight.add(1, 3)
        inflight.remove(1, 2)

        def no_read():
            raise AssertionError("read the file again")

        monkeypatch.setattr(inflight, "_read", no_read)
        assert inflight.count() == 1
        inflight.add(1, 4)
        assert inflight.count() == 2
        import json
        assert json.loads((tmp_path / "inflight.json").read_text()) == [
            {"chat_id": 1, "message_id": 3}, {"chat_id": 1, "message_id": 4}]


# B9 --------------------------- a failed first read never empties the file
class TestFailedReadIsNotPersisted:
    def test_inline_cache_unreadable_file_is_not_overwritten(self, tmp_path, monkeypatch):
        import json
        from pathlib import Path

        from bot.services import inline_cache

        path = tmp_path / "inline_cache.json"
        path.write_text(json.dumps({"video|https://a": {"file_id": "F", "kind": "video",
                                                         "t": 1.0}}), encoding="utf-8")
        inline_cache._reset_for_tests(path)
        real = Path.read_text

        def flaky(self, *a, **k):
            if self == path:
                raise OSError(24, "Too many open files")
            return real(self, *a, **k)

        monkeypatch.setattr(Path, "read_text", flaky)
        inline_cache.put("https://b", "video", file_id="G", kind="video")
        inline_cache.flush()
        monkeypatch.setattr(Path, "read_text", real)
        assert "video|https://a" in json.loads(path.read_text(encoding="utf-8"))
        inline_cache._reset_for_tests(path)
        assert inline_cache.get("https://a", "video")["file_id"] == "F", "read again later"

    def test_inline_cache_corrupt_file_is_moved_aside(self, tmp_path):
        from bot.services import inline_cache

        path = tmp_path / "inline_cache.json"
        path.write_text("{ not json", encoding="utf-8")
        inline_cache._reset_for_tests(path)
        assert inline_cache.get("https://a", "video") is None
        assert list(tmp_path.glob("inline_cache.json.corrupt-*")), "kept for inspection"

    def test_url_tokens_unreadable_file_is_not_overwritten(self, tmp_path, monkeypatch):
        import json
        import time
        from pathlib import Path

        from bot.services import url_tokens

        path = tmp_path / "url_tokens.json"
        path.write_text(json.dumps({"old": ["https://a", 42, time.time() + 3600]}),
                        encoding="utf-8")
        url_tokens._reset_for_tests(path)
        real = Path.read_text

        def flaky(self, *a, **k):
            if self == path:
                raise OSError(13, "Permission denied")
            return real(self, *a, **k)

        monkeypatch.setattr(Path, "read_text", flaky)
        new = url_tokens.put_url("https://b", 42)
        url_tokens.flush()
        assert "old" in json.loads(real(path, encoding="utf-8")), "not overwritten"
        monkeypatch.setattr(Path, "read_text", real)
        url_tokens.flush()  # readable again: merged, then saved
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert "old" in saved and new in saved
        assert url_tokens.get_url("old", 42) == "https://a"


# M1 -------------------------------- one account can't fill the shared queue
class TestPerAccountCaps:
    async def test_one_owner_cannot_fill_the_waiting_list(self):
        from bot.services import dl_queue

        q = dl_queue.DownloadQueue(slots=1, max_waiting=40, max_waiting_per_owner=3)
        gate = asyncio.Event()

        async def busy():
            await gate.wait()

        running = asyncio.ensure_future(q.run(busy, owner=1))
        mine = [asyncio.ensure_future(q.run(busy, owner=1)) for _ in range(3)]
        await asyncio.sleep(0.05)
        with pytest.raises(dl_queue.QueueFull):
            await q.run(busy, owner=1)
        other = asyncio.ensure_future(q.run(busy, owner=2))  # someone else still queues
        await asyncio.sleep(0.05)
        assert q.waiting == 4 and not other.done()
        gate.set()
        await asyncio.gather(running, *mine, other)

    def test_a_five_link_post_fits_the_default_cap(self):
        from bot.services import dl_queue

        assert dl_queue.DownloadQueue(slots=1).max_waiting_per_owner >= 5

    async def test_concurrent_analyses_are_capped_per_account(self, fx, monkeypatch):
        import bot.handlers.download as hd

        gate = asyncio.Event()
        started = []

        async def slow_extract(url):
            started.append(url)
            await gate.wait()
            raise RuntimeError("done")

        async def public(*a, **k):
            return False

        refunds = []
        monkeypatch.setattr(hd.download_manager, "extract_info", slow_extract)
        monkeypatch.setattr(hd, "_refuse_private_url", public)
        monkeypatch.setattr(hd.rate_limiter, "allow", lambda uid: (True, 0))
        monkeypatch.setattr(hd.rate_limiter, "refund", lambda uid: refunds.append(uid))
        monkeypatch.setattr(hd, "MAX_ANALYSES_PER_USER", 2, raising=False)
        tasks = [asyncio.ensure_future(hd.start_url_flow(fx.update(fx.msg(f"https://youtu.be/{i}")),
                                                          fx.ctx, f"https://youtu.be/{i}"))
                 for i in range(3)]
        await asyncio.sleep(0.1)
        assert len(started) == 2, "the third link waits for none of the pool"
        gate.set()
        await asyncio.gather(*tasks)
        assert refunds.count(42) >= 1


# B6 / H1 / H2 / B13 ------------------------------------------ network guards
import socket  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402


def _listener():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    return srv


def _http_server(handler):
    """A loopback HTTP server; `handler(conn)` answers each connection."""
    srv = _listener()
    stop = threading.Event()

    def loop():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                continue
            threading.Thread(target=handler, args=(conn, stop), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return srv, stop


class TestFragmentThreadsAreGuarded:
    def test_fragment_pool_threads_inherit_the_address_guard(self):
        import bot.services.downloader  # noqa: F401  (installs the guards)
        from yt_dlp.downloader import fragment

        from bot.utils.deadline import PrivateAddressRefused, deadline, public_only

        srv = _listener()
        port = srv.getsockname()[1]

        def connect():
            s = socket.socket()
            s.settimeout(2)
            try:
                s.connect(("127.0.0.1", port))
                return "connected"
            except PrivateAddressRefused:
                return "refused"
            finally:
                s.close()

        try:
            with public_only(), deadline(60):
                with fragment.concurrent.futures.ThreadPoolExecutor(2) as pool:
                    got = list(pool.map(lambda _: connect(), range(2)))
            assert got == ["refused", "refused"]
            # Outside a guarded job the same pool connects as before.
            with fragment.concurrent.futures.ThreadPoolExecutor(1) as pool:
                assert pool.submit(connect).result() == "connected"
        finally:
            srv.close()

    def test_fragment_pool_threads_inherit_cancel(self):
        import bot.services.downloader  # noqa: F401
        from yt_dlp.downloader import fragment

        from bot.utils.deadline import DeadlineExceeded, check, deadline

        ev = threading.Event()
        ev.set()
        with deadline(60, cancel=ev):
            with fragment.concurrent.futures.ThreadPoolExecutor(1) as pool:
                fut = pool.submit(check)
                with pytest.raises(DeadlineExceeded):
                    fut.result()


class TestCurlTransfersAreBounded:
    def test_slow_drip_body_stops_at_the_deadline(self):
        import bot.services.downloader  # noqa: F401
        from curl_cffi import requests as cr

        from bot.utils.deadline import deadline

        def drip(conn, stop):
            try:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
                while not stop.is_set():
                    conn.sendall(b"x")  # 2 bytes a second: beats any low-speed limit
                    time.sleep(0.5)
            except OSError:
                pass
            finally:
                conn.close()

        srv, stop = _http_server(drip)
        port = srv.getsockname()[1]
        started = time.monotonic()
        try:
            with pytest.raises(cr.RequestsError) as exc:
                with deadline(2):
                    s = cr.Session()
                    r = s.request("GET", f"http://127.0.0.1:{port}/", stream=True,
                                  timeout=(18, 18))
                    for _ in r.iter_content():
                        pass
            assert time.monotonic() - started < 10
            assert exc.value.code == 28, "CURLE_OPERATION_TIMEDOUT: the total timeout fired"
        finally:
            stop.set()
            srv.close()

    def test_a_private_destination_is_refused_inside_a_job(self):
        import bot.services.downloader  # noqa: F401
        from curl_cffi import requests as cr

        from bot.utils.deadline import deadline, public_only

        def ok(conn, stop):
            try:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nsecret")
            finally:
                conn.close()

        srv, stop = _http_server(ok)
        port = srv.getsockname()[1]
        try:
            with pytest.raises(cr.RequestsError, match="non-public"):
                with public_only(), deadline(20):
                    cr.Session().request("GET", f"http://127.0.0.1:{port}/", timeout=5)
            # Unguarded (the bot's own calls) it still works.
            assert cr.Session().request("GET", f"http://127.0.0.1:{port}/",
                                        timeout=5).text == "secret"
        finally:
            stop.set()
            srv.close()


class TestFfmpegHasAWallClock:
    def test_external_downloader_wait_stops_at_the_deadline(self):
        import subprocess
        import sys

        import bot.services.downloader  # noqa: F401
        from yt_dlp.downloader import external

        from bot.utils.deadline import DeadlineExceeded, deadline

        started = time.monotonic()
        proc = external.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                              stdin=subprocess.PIPE)
        try:
            with pytest.raises(DeadlineExceeded):
                with deadline(1):
                    proc.wait()
            assert time.monotonic() - started < 10
            assert proc.poll() is not None, "ffmpeg was killed, not left running"
        finally:
            if proc.poll() is None:
                proc.kill()

    def test_ffmpeg_gets_an_io_timeout(self):
        from bot.services.downloader import _base_opts

        args = _base_opts(host="example.com")["external_downloader_args"]["ffmpeg_i"]
        assert "-rw_timeout" in args


class TestPinterestProbeIsGuarded:
    def test_type_probe_runs_under_public_only(self, monkeypatch):
        import yt_dlp

        from bot.services import media_detect
        from bot.utils import deadline as dl

        seen = []

        class FakeYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                seen.append(getattr(dl._local, "public", None))
                return {"formats": [{"vcodec": "avc1", "height": 720}]}

        monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
        assert media_detect._detect_via_ytdlp("https://www.pinterest.com/pin/1/") == "video"
        assert seen and seen[0] is not None


# L5 / L4 ------------------------------------------------- logs and pins
class TestLogsAndPins:
    @pytest.mark.parametrize("rel", ["bot/services/downloader.py", "bot/handlers/download.py"])
    def test_logged_urls_lose_their_query_string(self, rel):
        import re

        src = (ROOT / rel).read_text(encoding="utf-8")
        raw = re.findall(r"\b(?:url|u)\[:\d+\]", src)
        assert not raw, f"log the URL through redact.url(), not raw: {raw}"

    def test_dependencies_are_pinned_except_yt_dlp(self):
        reqs = [line.split("#")[0].strip() for line in
                (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()]
        reqs = [r for r in reqs if r]
        for r in reqs:
            name = r.split("[")[0].split("=")[0].split(">")[0].split("<")[0]
            if name == "yt-dlp":
                assert ">=" in r, "yt-dlp stays a floor: it must update weekly"
            else:
                assert "==" in r or "<" in r, f"unbounded: {r}"


# Review follow-ups ---------------------------------------------------------
class TestCurlBehindTheProxy:
    def test_the_allowed_proxy_passes_and_others_are_refused(self):
        import bot.services.downloader  # noqa: F401
        from curl_cffi import requests as cr

        from bot.utils.deadline import deadline, public_only

        def proxy(conn, stop):  # answers the absolute-URI request itself
            try:
                conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            finally:
                conn.close()

        srv, stop = _http_server(proxy)
        port = srv.getsockname()[1]
        via = f"http://127.0.0.1:{port}"
        try:
            with public_only({("127.0.0.1", port)}), deadline(20):
                r = cr.Session().request("GET", "http://example.invalid/", proxy=via, timeout=5)
            assert r.text == "ok"
            with pytest.raises(cr.RequestsError):
                with public_only(), deadline(20):
                    cr.Session().request("GET", "http://example.invalid/", proxy=via, timeout=5)
        finally:
            stop.set()
            srv.close()


class TestYtDlpStillUsesThePatchedNames:
    """Canaries: the weekly yt-dlp update must fail the suite if a guard stops applying."""

    def test_fragment_pool(self):
        import inspect

        import bot.services.downloader  # noqa: F401  (installs the guards)
        from yt_dlp.downloader import fragment

        assert "concurrent.futures.ThreadPoolExecutor" in inspect.getsource(fragment)
        assert getattr(fragment.concurrent, "_deadline_guard", False)

    def test_ffmpeg_wait(self):
        import inspect

        import bot.services.downloader  # noqa: F401
        from yt_dlp.downloader import external

        src = inspect.getsource(external.FFmpegFD._call_downloader)
        assert "Popen(" in src and "proc.wait()" in src
        assert getattr(external.Popen, "_deadline_guard", False)

    def test_curl_request(self):
        import inspect

        import bot.services.downloader  # noqa: F401
        from curl_cffi import requests as cr
        from yt_dlp.networking import _curlcffi

        assert "session.request(" in inspect.getsource(_curlcffi.CurlCFFIRH._send)
        assert getattr(cr.Session.request, "_deadline_guard", False)

    def test_ffmpeg_byte_cap(self):
        from bot.config import DOWNLOAD_MAX_BYTES
        from bot.services.downloader import _base_opts

        args = _base_opts(host="example.com")["external_downloader_args"]["ffmpeg_o"]
        assert args == ["-fs", str(DOWNLOAD_MAX_BYTES)]


class TestInlineCountsBeforeBookkeeping:
    async def test_count_happens_before_the_storage_copy_is_deleted(
            self, inline_ctx, monkeypatch, tmp_path):
        import bot.handlers.download as hd
        import bot.handlers.inline as inl

        res = _result(tmp_path)
        order = []
        monkeypatch.setattr(inl.quota, "count", lambda uid: order.append("count"))

        async def delete(context, chat, mid):
            order.append("delete")

        async def send(*a, **k):
            return _storage_msg()

        monkeypatch.setattr(inl, "_quiet_delete", delete)
        monkeypatch.setattr(inl.download_manager, "download", lambda **kw: _coro(res))
        monkeypatch.setattr(inl.download_manager, "cleanup_result_files", lambda r: None)
        monkeypatch.setattr(hd, "_send_media", send)
        await inl.handle_chosen_inline_result(
            _update(chosen_inline_result=_chosen("vp:x")), inline_ctx)
        assert order[:2] == ["count", "delete"]


class TestInlineCacheUnreadableStaysUsable:
    def test_placeholders_survive_in_memory_then_merge(self, tmp_path, monkeypatch):
        import json
        from pathlib import Path

        from bot.services import inline_cache

        path = tmp_path / "inline_cache.json"
        path.write_text(json.dumps({"video|https://a": {"file_id": "F", "kind": "video",
                                                         "t": 1.0}}), encoding="utf-8")
        inline_cache._reset_for_tests(path)
        real = Path.read_text
        reads = []

        def flaky(self, *a, **k):
            if self == path:
                reads.append(1)
                raise OSError(5, "I/O error")
            return real(self, *a, **k)

        monkeypatch.setattr(Path, "read_text", flaky)
        inline_cache.put_meta("placeholder_video_v4", "PH")
        assert inline_cache.get_meta("placeholder_video_v4") == "PH", "no re-upload per query"
        assert len(reads) == 1, "not re-read on every lookup"
        inline_cache.flush()
        monkeypatch.setattr(Path, "read_text", real)
        inline_cache.put("https://b", "video", file_id="G", kind="video")
        inline_cache.flush()
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert {"video|https://a", "meta|placeholder_video_v4"} <= set(saved)


# Review round 2 ------------------------------------------------------------
class TestGuardsSurviveLayoutChanges:
    def test_missing_attributes_turn_a_guard_off_not_crash(self, caplog):
        import logging
        import types

        from bot.utils import deadline as dl

        caplog.set_level(logging.WARNING, logger="bot.utils.deadline")
        assert dl.install_ffmpeg_guard(types.SimpleNamespace()) is False
        assert dl.install_curl_guard(types.SimpleNamespace()) is False
        assert dl.install_fragment_guard(types.SimpleNamespace()) is False
        assert dl.install_socks_guard(types.SimpleNamespace()) is False
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) >= 4

    def test_one_startup_line_lists_the_guards(self, caplog):
        import logging

        from bot.utils import deadline as dl

        caplog.set_level(logging.INFO, logger="bot.utils.deadline")
        state = dl.install_network_guards()
        assert state == {"socks": True, "curl": True, "fragments": True, "ffmpeg": True}
        lines = [r.getMessage() for r in caplog.records if "network guards:" in r.getMessage()]
        assert lines == ["network guards: socks=on curl=on fragments=on ffmpeg=on"]

    def test_fragment_shim_copies_only_what_fragment_uses(self):
        import inspect
        import re

        import bot.services.downloader  # noqa: F401
        from yt_dlp.downloader import fragment

        used = set(re.findall(r"concurrent\.futures\.(\w+)", inspect.getsource(fragment)))
        shim = {k for k in vars(fragment.concurrent.futures)}
        assert used <= shim, f"fragment.py uses {used - shim}"
        assert shim == {"ThreadPoolExecutor", "TimeoutError"}


class TestFfmpegArgsReachTheCommandLine:
    @pytest.mark.skipif(not __import__("shutil").which("ffmpeg"), reason="needs FFmpeg")
    def test_rw_timeout_and_fs_are_in_ffmpegs_argv(self, monkeypatch, tmp_path):
        import shutil

        import yt_dlp
        from yt_dlp.downloader import external

        from bot.services.downloader import _base_opts

        captured = []

        class FakeProc:
            def __init__(self, args, **kw):
                captured.append(list(args))

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def wait(self, timeout=None):
                return 0

        opts = _base_opts(host="example.com")
        opts["ffmpeg_location"] = shutil.which("ffmpeg")
        ydl = yt_dlp.YoutubeDL({**opts, "quiet": True})
        fd = external.FFmpegFD(ydl, ydl.params)
        monkeypatch.setattr(external, "Popen", FakeProc)
        info = {"id": "x", "url": "http://example.com/x.m3u8", "protocol": "m3u8",
                "ext": "mp4", "http_headers": {}}
        fd._call_downloader(str(tmp_path / "o.mp4.part"), info)
        argv = captured[0]
        i = argv.index("-rw_timeout")
        assert argv[i + 1] == "30000000" and i < argv.index("-i")
        j = argv.index("-fs")
        assert j > argv.index("-i")

    def test_fs_never_truncates_below_a_sendable_size(self, monkeypatch):
        import bot.services.downloader as dl

        monkeypatch.setattr(dl, "DOWNLOAD_MAX_BYTES", 1000)
        fs = int(dl._base_opts(host="example.com")["external_downloader_args"]["ffmpeg_o"][1])
        # A file cut at -fs is always over the send limit, so it is reported
        # as too big, never delivered as if it were complete.
        assert fs > dl.MAX_FILE_SIZE_BYTES


class TestRound2Minor:
    async def test_unknown_badrequest_on_fresh_swap_says_refused_and_keeps_the_file(
            self, inline_ctx, monkeypatch, tmp_path, no_sleep):
        import bot.handlers.download as hd
        import bot.handlers.inline as inl
        from bot.services import inline_cache
        from telegram.error import BadRequest

        res = _result(tmp_path)

        async def odd(**kw):
            raise BadRequest("Bad Request: something unexpected")

        async def send(*a, **k):
            return _storage_msg()

        monkeypatch.setattr(inline_ctx.bot, "edit_message_media", odd)
        monkeypatch.setattr(inl.download_manager, "download", lambda **kw: _coro(res))
        monkeypatch.setattr(inl.download_manager, "cleanup_result_files", lambda r: None)
        monkeypatch.setattr(hd, "_send_media", send)
        await inl.handle_chosen_inline_result(
            _update(chosen_inline_result=_chosen("vp:x")), inline_ctx)
        assert "refused" in inline_ctx.bot.captions[-1] and no_sleep == []
        assert inline_cache.get(URL, inl._key("video"))["file_id"] == "NEWVID"

    async def test_unknown_badrequest_on_cache_hit_keeps_the_entry(
            self, inline_ctx, monkeypatch, no_sleep):
        import bot.handlers.inline as inl
        from bot.services import inline_cache
        from telegram.error import BadRequest

        inline_cache.put(URL, inl._key("video"), file_id="GOOD", kind="video", title="T")

        async def odd(**kw):
            raise BadRequest("Bad Request: something unexpected")

        monkeypatch.setattr(inline_ctx.bot, "edit_message_media", odd)
        monkeypatch.setattr(inl.download_manager, "download",
                            lambda **k: pytest.fail("not a file refusal: no download"))
        await inl.handle_chosen_inline_result(
            _update(chosen_inline_result=_chosen("vp:x")), inline_ctx)
        assert "refused" in inline_ctx.bot.captions[-1]
        assert inline_cache.get(URL, inl._key("video"))["file_id"] == "GOOD"

    async def test_temp_sweep_is_not_on_the_heartbeat_thread(self, monkeypatch):
        import threading
        from types import SimpleNamespace

        import bot.main as main

        where = []
        monkeypatch.setattr(main, "_sweep_temp_files",
                            lambda: (where.append(threading.current_thread().name), 0)[1])
        await main.cleanup_job(SimpleNamespace())
        assert where and not where[0].startswith("housekeeping")

    async def test_admins_are_exempt_from_the_per_owner_waiting_cap(self, monkeypatch):
        from bot.services import dl_queue

        monkeypatch.setattr(dl_queue, "ADMIN_IDS", {1})
        q = dl_queue.DownloadQueue(slots=1, max_waiting=40, max_waiting_per_owner=1)
        gate = asyncio.Event()

        async def busy():
            await gate.wait()

        tasks = [asyncio.ensure_future(q.run(busy, owner=1)) for _ in range(3)]
        await asyncio.sleep(0.05)
        assert q.waiting == 2 and not any(t.done() for t in tasks)
        gate.set()
        await asyncio.gather(*tasks)

    def test_prefs_readers_are_not_blocked_by_the_disk_write(self, tmp_path, monkeypatch):
        import threading

        from bot.services import user_prefs

        user_prefs._reset_for_tests(tmp_path / "prefs.json")
        user_prefs.set_pref(1, "mode", "video")
        writing, release = threading.Event(), threading.Event()
        real_fsync = user_prefs.os.fsync

        def slow_fsync(fd):
            writing.set()
            release.wait(5)
            real_fsync(fd)

        monkeypatch.setattr(user_prefs.os, "fsync", slow_fsync)
        t = threading.Thread(target=user_prefs.set_pref, args=(2, "mode", "audio"))
        t.start()
        try:
            assert writing.wait(5)
            got = []
            reader = threading.Thread(target=lambda: got.append(user_prefs.get(1)))
            reader.start()
            reader.join(1)
            assert got and got[0]["mode"] == "video", "get() waited for the fsync"
        finally:
            release.set()
            t.join(5)
        assert user_prefs.get(2)["mode"] == "audio"
