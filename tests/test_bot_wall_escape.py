"""
A persistent YouTube bot wall is an IP-level refusal: every cookieless client
shares the address, so walking them all just burns time. But a signed-in
(cookie) rung and the `android` client are measured to get past it through
the same exit (2026-11-29, WARP: cookies 3/3 at full quality, android 1/1),
so the ladder must skip TO them instead of giving up.
"""
from __future__ import annotations

from pathlib import Path

import pytest

import bot.services.downloader as dl
from tests.test_strategies import FakeYDL, fake_ydl  # noqa: F401  (fixture)

WALL = "Sign in to confirm you're not a bot"


def _walled_unless(passes):
    calls = []

    def extract(self, url, download=False):
        label = FakeYDL.opts_client() + ("+cookies" if self.__class__.last_opts.get("cookiefile") else "")
        calls.append(label)
        if label in passes:
            return dict(FakeYDL.result)
        raise dl.yt_dlp.utils.DownloadError(WALL)

    return calls, extract


@pytest.fixture
def no_rotation(monkeypatch):
    monkeypatch.setattr(dl, "PROXY", "")
    monkeypatch.setattr(dl, "rotate_warp_ip", lambda **kw: False)


@pytest.fixture
def with_cookies(monkeypatch, tmp_path):
    jar = tmp_path / "cookies.job_x.txt"
    jar.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setattr(dl, "_cookie_jar_for_job", lambda: Path(jar))
    return jar


class TestMetadataLadder:
    def test_no_cookies_tries_android_then_gives_up(self, fake_ydl, no_rotation, monkeypatch):
        calls, extract = _walled_unless(set())
        monkeypatch.setattr(FakeYDL, "extract_info", extract)
        with pytest.raises(dl.yt_dlp.utils.DownloadError):
            dl._extract_info_sync("https://www.youtube.com/watch?v=abc")
        assert calls == ["visionos", "default", "android"], calls

    def test_android_gets_past_the_wall(self, fake_ydl, no_rotation, monkeypatch):
        calls, extract = _walled_unless({"android"})
        monkeypatch.setattr(FakeYDL, "extract_info", extract)
        info = dl._extract_info_sync("https://www.youtube.com/watch?v=abc")
        assert info["title"] == "ok"
        assert calls == ["visionos", "default", "android"], calls

    def test_cookies_get_past_the_wall_before_android(self, fake_ydl, no_rotation,
                                                      with_cookies, monkeypatch):
        calls, extract = _walled_unless({"default+cookies"})
        monkeypatch.setattr(FakeYDL, "extract_info", extract)
        info = dl._extract_info_sync("https://www.youtube.com/watch?v=abc")
        assert info["title"] == "ok"
        assert calls == ["visionos", "default", "default+cookies"], calls

    def test_walled_cookies_fall_to_android(self, fake_ydl, no_rotation, with_cookies,
                                            monkeypatch):
        calls, extract = _walled_unless({"android"})
        monkeypatch.setattr(FakeYDL, "extract_info", extract)
        dl._extract_info_sync("https://www.youtube.com/watch?v=abc")
        assert calls == ["visionos", "default", "default+cookies", "android"], calls


class TestDownloadLadder:
    @staticmethod
    def _run(url, opts=None):
        mgr = dl.DownloadManager.__new__(dl.DownloadManager)
        base = {"format": "b[height<=1080]/bv*+ba/b", "http_headers": {}}
        base.update(opts or {})
        return mgr._extract_with_format_fallback(base, url, "t", job_id="wall1")

    def test_cookies_get_past_the_wall(self, fake_ydl, no_rotation, with_cookies,
                                       monkeypatch):
        calls, extract = _walled_unless({"default+cookies"})
        monkeypatch.setattr(FakeYDL, "extract_info", extract)
        info, _, _ = self._run("https://www.youtube.com/watch?v=abc",
                               {"cookiefile": str(with_cookies)})
        assert info["title"] == "ok"
        assert calls[:2] == ["visionos", "default"] and calls[-1] == "default+cookies", calls
        assert "android_vr" not in calls

    def test_no_cookies_tries_android_then_gives_up(self, fake_ydl, no_rotation, monkeypatch):
        calls, extract = _walled_unless(set())
        monkeypatch.setattr(FakeYDL, "extract_info", extract)
        with pytest.raises(dl.yt_dlp.utils.DownloadError):
            self._run("https://www.youtube.com/watch?v=abc")
        assert calls == ["visionos", "default", "android"], calls
