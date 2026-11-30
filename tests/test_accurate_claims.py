"""
What the bot advertises must match what works from this server (checked
2026-11-30; see docs/OPERATIONS.md "Site status and fixes").
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import bot.config as config
import bot.handlers.start as start
import bot.services.downloader as dl


def test_headline_texts_do_not_promise_broken_sites():
    for text in (config._DEFAULT_DESCRIPTION, config._DEFAULT_SHORT_DESCRIPTION,
                 start.help_text("bot")):
        assert "TikTok" not in text


def test_threads_is_not_listed():
    # yt-dlp has no Threads extractor at all.
    assert "Threads" not in {name for name, _ in config.SUPPORTED_PLATFORMS}


def test_default_unavailable_list():
    # The DEFAULT, not the running value: the server's .env overrides it (e.g.
    # drops TikTok once region proxies are in), and the suite runs there too.
    default = config.parse_platform_list(config.PLATFORMS_UNAVAILABLE_DEFAULT)
    assert default >= {"tiktok", "reddit", "rumble", "vimeo"}
    assert "snapchat" not in default  # fixed by site_fixes


def test_unavailable_list_is_parsed_from_the_env_value():
    assert config.parse_platform_list(" Reddit, ,RUMBLE ") == {"reddit", "rumble"}
    assert config.parse_platform_list("") == frozenset()


async def test_platforms_separates_unavailable_sites(monkeypatch):
    sent = []

    async def reply_text(text, **kw):
        sent.append(text)

    monkeypatch.setattr(start, "PLATFORMS_UNAVAILABLE", frozenset({"tiktok", "reddit"}))
    monkeypatch.setattr(start, "_kb", lambda update: None)
    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text),
                             effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(id=1, type="private"))
    await start.cmd_platforms(update, SimpleNamespace())
    text = sent[0]
    available, _, unavailable = text.partition("Temporarily unavailable")
    assert "<b>YouTube</b>" in available and "<b>SoundCloud</b>" in available
    assert "TikTok" not in available and "Reddit" not in available
    assert "TikTok" in unavailable and "Reddit" in unavailable


async def test_nothing_unavailable_shows_no_section(monkeypatch):
    sent = []

    async def reply_text(text, **kw):
        sent.append(text)

    monkeypatch.setattr(start, "PLATFORMS_UNAVAILABLE", frozenset())
    monkeypatch.setattr(start, "_kb", lambda update: None)
    update = SimpleNamespace(effective_message=SimpleNamespace(reply_text=reply_text),
                             effective_user=SimpleNamespace(id=1),
                             effective_chat=SimpleNamespace(id=1, type="private"))
    await start.cmd_platforms(update, SimpleNamespace())
    assert "Temporarily unavailable" not in sent[0] and "TikTok" in sent[0]


@pytest.mark.parametrize("raw", [
    "ERROR: [Reddit] 90bu6w: Account authentication is required. Use --cookies-from-browser "
    "or --cookies for the authentication.",
])
def test_reddit_login_wall_is_explained(raw):
    out = dl.DownloadManager._friendly_error(raw)
    assert "Reddit" in out and "--cookies" not in out
    assert out != "Account authentication is required."


def test_drm_is_explained():
    out = dl.DownloadManager._friendly_error(
        "ERROR: This format is DRM protected; Try selecting another format with --format")
    assert "DRM" in out and "--format" not in out
