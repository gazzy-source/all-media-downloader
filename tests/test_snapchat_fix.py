"""
Snapchat moved Spotlight pages to Next.js's app router: there is no
__NEXT_DATA__ any more, so yt-dlp's extractor fails ("Unable to extract
next.js data") from every connection. The page still carries a schema.org
VideoObject whose contentUrl is the public mp4 on Snapchat's CDN (measured
2026-11-30: page 200 and CDN 206 video/mp4 from home and from the VPS).
"""
from __future__ import annotations

import json

import pytest
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import ExtractorError

from bot.utils import site_fixes

LD = {
    "@context": "https://schema.org", "@type": "VideoObject",
    "contentUrl": "https://cf-st.sc-cdn.net/d/abc.27.IRZXSOY?mo=x",
    "thumbnailUrl": "https://cf-st.sc-cdn.net/d/abc.256.IRZXSOY",
    "description": "Haley Reacts to Spotlights", "duration": "PT7S",
    "width": 540, "height": 720,
}
PAGE = ('<html><head><meta property="og:title" content="Spotlight by Haley"/>'
        f'<script type="application/ld+json">{json.dumps(LD)}</script></head></html>')


def _ie_class(fail_with="Unable to extract next.js data", page=PAGE):
    class SnapchatSpotlightIE(InfoExtractor):
        _VALID_URL = r"https?://(?:www\.)?snapchat\.com/(?:@[^/]+/)?spotlight/(?P<id>\w+)"

        def _real_extract(self, url):
            raise ExtractorError(fail_with)

        def _download_webpage(self, url, video_id, *a, **k):
            return page

    return SnapchatSpotlightIE


def _run(cls, url="https://www.snapchat.com/spotlight/W7_EDlXWTBiXAEEniNoMPwAAYY2"):
    mod = type("m", (), {"SnapchatSpotlightIE": cls})
    assert site_fixes.install_snapchat_fix(mod) is True
    import yt_dlp

    ie = cls(yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}))
    return ie._real_extract(url)


def test_falls_back_to_the_pages_video_object():
    info = _run(_ie_class())
    assert info["url"] == LD["contentUrl"]
    assert info["id"] == "W7_EDlXWTBiXAEEniNoMPwAAYY2" and info["ext"] == "mp4"
    assert info["duration"] == 7 and info["height"] == 720
    assert info["title"]


def test_other_errors_are_not_swallowed():
    with pytest.raises(ExtractorError, match="geo"):
        _run(_ie_class(fail_with="This video is not available in your country (geo)"))


def test_a_page_without_a_video_says_so():
    with pytest.raises(ExtractorError, match="no video"):
        _run(_ie_class(page="<html></html>"))


def test_missing_extractor_turns_the_fix_off():
    assert site_fixes.install_snapchat_fix(type("m", (), {})) is False


@pytest.mark.canary
def test_yt_dlp_still_reads_next_data():
    """Canary: once yt-dlp stops relying on __NEXT_DATA__, drop this fix."""
    import inspect

    from yt_dlp.extractor import snapchat

    fn = snapchat.SnapchatSpotlightIE._real_extract
    fn = getattr(fn, "_orig", fn)  # the fix wraps it once bot.services.downloader is imported
    assert "_search_nextjs_data" in inspect.getsource(fn), \
        "yt-dlp changed the Snapchat extractor: remove site_fixes.install_snapchat_fix"


def test_several_video_objects_pick_the_one_for_this_video():
    vid = "W7_EDlXWTBiXAEEniNoMPwAAYY2"
    other = {**LD, "contentUrl": "https://cf-st.sc-cdn.net/d/other.27.mp4",
             "url": "https://www.snapchat.com/spotlight/SOMEONE_ELSE"}
    mine = {**LD, "contentUrl": "https://cf-st.sc-cdn.net/d/mine.27.mp4",
            "embedUrl": f"https://www.snapchat.com/embed/spotlight/{vid}"}
    page = "".join(f'<script type="application/ld+json">{json.dumps(o)}</script>'
                   for o in (other, mine))
    info = _run(_ie_class(page=f"<html><head>{page}</head></html>"))
    assert info["url"] == mine["contentUrl"]


def test_several_unrelated_video_objects_keep_the_first():
    a = {**LD, "contentUrl": "https://cf-st.sc-cdn.net/d/a.mp4"}
    b = {**LD, "contentUrl": "https://cf-st.sc-cdn.net/d/b.mp4"}
    page = "".join(f'<script type="application/ld+json">{json.dumps(o)}</script>' for o in (a, b))
    assert _run(_ie_class(page=f"<html>{page}</html>"))["url"] == a["contentUrl"]
