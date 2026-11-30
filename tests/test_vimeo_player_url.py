"""
Vimeo's web client now demands a login for anonymous requests ("The web
client only works when logged-in"), even on public videos — from a home
connection too, on yt-dlp 2026.11.23 and the 2026.11.24 pre-release. The
embedded player (player.vimeo.com/video/<id>) still serves them: measured
2026-11-30 from home and from the VPS, 720p. Plain video links are rewritten
to it before yt-dlp sees them.
"""
from __future__ import annotations

import pytest

import bot.services.downloader as dl


@pytest.mark.parametrize("url,want", [
    ("https://vimeo.com/76979871", "https://player.vimeo.com/video/76979871"),
    ("https://www.vimeo.com/76979871/", "https://player.vimeo.com/video/76979871"),
    ("http://vimeo.com/76979871?share=copy", "https://player.vimeo.com/video/76979871"),
    # unlisted: the hash must come along
    ("https://vimeo.com/76979871/abcdef1234", "https://player.vimeo.com/video/76979871?h=abcdef1234"),
    ("https://vimeo.com/76979871?h=abcdef1234", "https://player.vimeo.com/video/76979871?h=abcdef1234"),
    ("https://vimeo.com/channels/staffpicks/76979871", "https://player.vimeo.com/video/76979871"),
    ("https://vimeo.com/groups/shortfilms/videos/76979871", "https://player.vimeo.com/video/76979871"),
])
def test_video_links_go_to_the_player(url, want):
    assert dl._extractor_url(url) == want


@pytest.mark.parametrize("url", [
    "https://player.vimeo.com/video/76979871",        # already the player
    "https://vimeo.com/channels/staffpicks",          # a channel, not a video
    "https://vimeo.com/user12345",                    # a profile
    "https://vimeo.com/showcase/123456",              # showcase/album
    "https://www.youtube.com/watch?v=76979871",       # other sites untouched
    "https://notvimeo.com/76979871",
])
def test_everything_else_is_untouched(url):
    assert dl._extractor_url(url) == url


def test_extract_uses_the_player_url(monkeypatch):
    seen = []

    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            seen.append(url)
            return {"title": "ok", "formats": []}

    monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(dl, "_cookie_jar_for_job", lambda: None)
    monkeypatch.setattr(dl, "_resolved_impersonate", lambda: None)
    dl._extract_info_sync("https://vimeo.com/76979871")
    assert seen == ["https://player.vimeo.com/video/76979871"]
