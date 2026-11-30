"""
yt-dlp's Tumblr extractor fetches http://<blog>.tumblr.com/post/<id> with a
"WhatsApp/2.0" User-Agent. Tumblr now answers that address with 403 for any
client; https://www.tumblr.com/<blog>/<id> returns the post (measured
2026-11-30, curl and yt-dlp, home and VPS). The fix fetches that form.
"""
from __future__ import annotations

import pytest

from bot.utils import site_fixes


class FakeIE:
    calls: list = []

    def _download_webpage_handle(self, url_or_request, video_id=None, *a, headers=None, **k):
        FakeIE.calls.append((url_or_request, dict(headers or {})))
        return "page", None


@pytest.fixture
def ie():
    FakeIE.calls = []
    cls = type("TumblrIE", (FakeIE,), {})
    mod = type("m", (), {"TumblrIE": cls})
    assert site_fixes.install_tumblr_fix(mod) is True
    return cls()


def test_post_page_is_fetched_from_www(ie):
    ie._download_webpage_handle("http://nasa.tumblr.com/post/709432516486463488", "709",
                                headers={"User-Agent": "WhatsApp/2.0"})
    url, headers = FakeIE.calls[-1]
    assert url == "https://www.tumblr.com/nasa/709432516486463488"
    assert "User-Agent" not in headers, "the stale WhatsApp UA goes; impersonation sets one"


def test_other_requests_are_untouched(ie):
    ie._download_webpage_handle("https://www.tumblr.com/login", "login",
                                headers={"User-Agent": "X"})
    assert FakeIE.calls[-1] == ("https://www.tumblr.com/login", {"User-Agent": "X"})


def test_idempotent():
    cls = type("TumblrIE", (FakeIE,), {})
    mod = type("m", (), {"TumblrIE": cls})
    assert site_fixes.install_tumblr_fix(mod) is True
    first = cls._download_webpage_handle
    assert site_fixes.install_tumblr_fix(mod) is True
    assert cls._download_webpage_handle is first


def test_missing_extractor_turns_the_fix_off():
    assert site_fixes.install_tumblr_fix(type("m", (), {})) is False


@pytest.mark.canary
def test_yt_dlp_still_builds_the_old_address():
    """Canary: when yt-dlp stops using <blog>.tumblr.com/post/, drop this fix."""
    import inspect

    from yt_dlp.extractor import tumblr

    src = inspect.getsource(tumblr.TumblrIE._real_extract)
    assert ".tumblr.com/post/" in src, "yt-dlp changed Tumblr's URL: remove site_fixes.install_tumblr_fix"
