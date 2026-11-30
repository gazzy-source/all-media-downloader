"""Pytest shared fixtures and environment setup."""
from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

# Ensure project root is importable no matter where pytest is invoked from
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# bot.config reads env at import time — set BEFORE any bot.* import.
# os.environ wins over .env (load_dotenv does not override existing vars).
_SANDBOX = Path(tempfile.mkdtemp(prefix="amb_test_"))
# Removed at exit: 34 of these piled up in /tmp on the production host.
atexit.register(shutil.rmtree, _SANDBOX, ignore_errors=True)
os.environ["TEMP_DIR"] = str(_SANDBOX / "temp")
os.environ["DOWNLOAD_DIR"] = str(_SANDBOX / "downloads")
# Do not let the developer machine's optional FFmpeg installation or WinGet
# tree influence tests (these paths may be private or unreadable in CI/sandbox).
os.environ["LOCALAPPDATA"] = str(_SANDBOX / "localappdata")
os.environ["FFMPEG_LOCATION"] = ""
os.environ["FFMPEG_PATH"] = ""
# Never the deployment's data/: running the suite on the server used to append
# fake rows to the real history.json / stats.json and touch inflight.json.
os.environ["DATA_DIR"] = str(_SANDBOX / "data")
# The download allowance counts but never blocks in the general suite (one
# fake user makes hundreds of downloads); tests/test_download_packs.py turns
# it on against its own database.
os.environ["PAYWALL_ENABLED"] = "0"
os.environ["AUTO_DOWNLOAD_ALWAYS"] = "0"
os.environ["DM_FAST_AUTO"] = "0"
os.environ["AUTO_DOWNLOAD_GROUPS"] = "1"
# Keep cookies out of the test run. Unsetting is not enough: config falls back
# to <app>/cookies.txt, which on the server is the operator's real login.
os.environ["COOKIES_FILE"] = str(_SANDBOX / "no-cookies.txt")
# The suite runs on the server too (deploy and the weekly yt-dlp update), whose
# .env tunes these. Tests assert on the defaults, so pin them; the region proxy
# file must never be the real one (it holds credentials).
os.environ["PLATFORMS_UNAVAILABLE"] = "TikTok,Reddit,Rumble,Vimeo"
os.environ["REGION_PROXIES_FILE"] = str(_SANDBOX / "no-region-proxies.txt")
os.environ["REGION_PROXY_HOSTS"] = "tiktok.com"
os.environ["PROXY_IP_FAMILY"] = "auto"


# ---------------------------------------------------------------------------
# Duck-typed Telegram fakes (real telegram.Update is a pydantic model and
# would reject non-Message objects; handlers only use attributes, so plain
# objects work fine).
# ---------------------------------------------------------------------------
@dataclass
class FakeUser:
    id: int = 42
    username: str = "tester"


@dataclass
class FakeChat:
    id: int = 100
    type: str = "private"
    title: str | None = None


@dataclass
class FakeMessage:
    text: str | None = None
    caption: str | None = None
    from_user: Any = None
    chat: FakeChat = field(default_factory=FakeChat)
    message_id: int = 555
    replies: list = field(default_factory=list)
    edits: list = field(default_factory=list)
    children: list = field(default_factory=list)
    deleted: bool = False
    _next_id: int = 1000

    async def reply_text(self, text, **kw):
        m = FakeMessage(text=text, chat=self.chat, from_user=self.from_user,
                        message_id=self._next_id)
        self._next_id += 1
        m.replies = self.replies
        self.replies.append((text, kw))
        self.children.append(m)
        return m

    async def edit_text(self, text, **kw):
        self.edits.append((text, kw))
        return self

    async def delete(self, **kw):
        self.deleted = True
        return True


@dataclass
class FakeCallbackQuery:
    data: str | None = "go:abc"
    from_user: FakeUser = field(default_factory=FakeUser)
    message: FakeMessage | None = field(default_factory=FakeMessage)
    answers: list = field(default_factory=list)
    edits: list = field(default_factory=list)

    async def answer(self, text=None, **kw):
        self.answers.append((text, kw))
        return True

    async def edit_message_text(self, text, **kw):
        self.edits.append((text, kw))
        return True


class FakeUpdate:
    """Duck-typed Update: only attributes the handlers actually use."""

    def __init__(self, message: FakeMessage | None = None,
                 callback_query: FakeCallbackQuery | None = None,
                 effective_user: FakeUser | None = None):
        if message is not None and message.from_user is None:
            message.from_user = effective_user or FakeUser()
        self.effective_message = message
        self.callback_query = callback_query
        # Real Updates always carry these; set when the message is an edit.
        self.edited_message = None
        self.edited_channel_post = None
        self.effective_user = effective_user or (
            message.from_user if message is not None else
            (callback_query.from_user if callback_query else None)
        )
        self.effective_chat = message.chat if message is not None else (
            callback_query.message.chat if callback_query and callback_query.message else None
        )


class FakeBot:
    def __init__(self):
        self.sent: list[tuple[str, tuple, dict]] = []
        self.chat_actions: list[tuple[int, str]] = []
        self.edits: list = []
        self.media_edits: list = []
        self.deletes: list = []

    async def send_chat_action(self, chat_id, action, **kw):
        self.chat_actions.append((chat_id, action))
        return True

    async def send_message(self, chat_id, text, **kw):
        self.sent.append(("send_message", (chat_id, text), kw))
        return FakeMessage(text=text, chat=FakeChat(id=chat_id))

    async def send_video(self, chat_id, video=None, **kw):
        self.sent.append(("send_video", (chat_id,), kw))
        return FakeMessage(chat=FakeChat(id=chat_id))

    async def send_audio(self, chat_id, audio=None, **kw):
        self.sent.append(("send_audio", (chat_id,), kw))
        return FakeMessage(chat=FakeChat(id=chat_id))

    async def send_photo(self, chat_id, photo=None, **kw):
        self.sent.append(("send_photo", (chat_id,), kw))
        return FakeMessage(chat=FakeChat(id=chat_id))

    async def send_document(self, chat_id, document=None, **kw):
        self.sent.append(("send_document", (chat_id,), kw))
        return FakeMessage(chat=FakeChat(id=chat_id))

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
        self.edits.append((text, chat_id, message_id, kw))
        return True

    # Kept in step with telegram.Bot: a missing method here fails as an
    # AttributeError deep inside a handler instead of exercising the code.
    async def edit_message_media(self, chat_id=None, message_id=None, media=None, **kw):
        self.media_edits.append((chat_id, message_id, media, kw))
        return True

    async def delete_message(self, chat_id=None, message_id=None, **kw):
        self.deletes.append((chat_id, message_id))
        return True


class FakeContext:
    def __init__(self):
        self.bot = FakeBot()


def make_update(message=None, callback_query=None, effective_user=None):
    return FakeUpdate(message=message, callback_query=callback_query,
                      effective_user=effective_user)


@pytest.fixture
def fx():
    """Bundle of fakes for handler tests."""
    return SimpleBundle()


class SimpleBundle:
    def __init__(self):
        self.user = FakeUser()
        self.chat = FakeChat()
        self.ctx = FakeContext()

    def msg(self, text=""):
        return FakeMessage(text=text, chat=self.chat, from_user=self.user)

    def update(self, message=None, callback_query=None):
        return make_update(message=message, callback_query=callback_query,
                           effective_user=self.user)


@pytest.fixture(autouse=True)
def _neutral_network_config(monkeypatch):
    """
    Pin PROXY/PROXY_HOSTS to "no proxy configured" for every test.

    These are read from the deployment's .env, so without this a server that
    actually configures a proxy runs a different code path than CI and tests
    pass locally while failing in production (exactly what happened when
    PROXY_HOSTS was introduced). Tests that exercise proxying set both
    explicitly.
    """
    import bot.services.downloader as dl

    monkeypatch.setattr(dl, "PROXY", None)
    monkeypatch.setattr(dl, "PROXY_HOSTS", ())


@pytest.fixture(autouse=True)
def _no_pot_probe(monkeypatch):
    """
    Pin the PO-token probe to "no provider" so tests never hit the network or
    change behaviour based on whether a bgutil server happens to run locally.
    Tests that exercise the probe itself reset these two globals themselves.
    """
    import bot.services.downloader as dl

    monkeypatch.setattr(dl, "_POT_RESOLVED", True)
    monkeypatch.setattr(dl, "_POT_ARGS", {})


@pytest.fixture(autouse=True)
def _clean_global_state():
    """Keep global stores isolated between tests."""
    from bot.services.rate_limit import rate_limiter
    from bot.services.session import sessions

    rate_limiter._hits.clear()
    sessions._sessions.clear()
    sessions._by_user.clear()
    yield
    rate_limiter._hits.clear()
    sessions._sessions.clear()
    sessions._by_user.clear()


@pytest.fixture(autouse=True)
def _no_dns_in_url_guard(monkeypatch):
    """
    The private-address guard resolves hostnames. Keep the suite hermetic:
    handler and downloader tests use made-up URLs and must not need DNS.
    Tests of the guard itself call bot.utils.safe_fetch directly (or re-patch).
    """
    import bot.handlers.download as hd
    import bot.services.downloader as dl

    monkeypatch.setattr(hd, "check_public_url", lambda url: None)
    monkeypatch.setattr(dl, "check_public_url", lambda url: None)


@pytest.fixture(autouse=True)
def _no_youtube_search_api(monkeypatch):
    """Inline search tries YouTube's API first; tests must never reach it."""
    import bot.services.yt_search as yt_search

    def offline(query):
        raise RuntimeError("search API disabled in tests")

    monkeypatch.setattr(yt_search, "_innertube_search", offline)
