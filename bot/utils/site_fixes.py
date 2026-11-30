"""
Targeted runtime fixes for yt-dlp extractors a site change broke before
yt-dlp shipped a fix. Each one is idempotent, turns itself off (with a log
line) when yt-dlp's layout no longer matches, and has a canary test that
fails once yt-dlp changes the code it works around, so it can be removed.
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# Tumblr: yt-dlp fetches http://<blog>.tumblr.com/post/<id> with a "WhatsApp/2.0"
# User-Agent. Tumblr now answers that address with 403 for every client while
# https://www.tumblr.com/<blog>/<id> returns the post (measured 2026-11-30,
# home and VPS, yt-dlp 2026.11.23 and the 2026.11.24 pre-release).
_OLD_TUMBLR_POST = re.compile(r"https?://([A-Za-z0-9-]+)\.tumblr\.com/post/(\d+)")


def install_tumblr_fix(tumblr=None) -> bool:
    """Fetch Tumblr posts from www.tumblr.com. True when the fix is active."""
    if tumblr is None:
        try:
            from yt_dlp.extractor import tumblr
        except Exception:  # noqa: BLE001 - yt-dlp layout changed
            logger.warning("site fix tumblr: yt-dlp has no tumblr extractor; off")
            return False
    ie = getattr(tumblr, "TumblrIE", None)
    orig = getattr(ie, "_download_webpage_handle", None) if ie is not None else None
    if orig is None:
        logger.warning("site fix tumblr: TumblrIE layout changed; off")
        return False
    if getattr(orig, "_site_fix", False):
        return True

    def _download_webpage_handle(self, url_or_request, *args, **kwargs):
        if isinstance(url_or_request, str):
            m = _OLD_TUMBLR_POST.fullmatch(url_or_request)
            if m:
                url_or_request = f"https://www.tumblr.com/{m.group(1)}/{m.group(2)}"
                headers = dict(kwargs.get("headers") or {})
                if headers.get("User-Agent") == "WhatsApp/2.0":
                    del headers["User-Agent"]  # impersonation sends a matching one
                kwargs["headers"] = headers
        return orig(self, url_or_request, *args, **kwargs)

    _download_webpage_handle._site_fix = True
    ie._download_webpage_handle = _download_webpage_handle
    return True


def install_snapchat_fix(snapchat=None) -> bool:
    """
    Snapchat Spotlight from the page's schema.org VideoObject. True when active.

    Snapchat moved Spotlight to Next.js's app router: there is no __NEXT_DATA__
    any more, so yt-dlp fails with "Unable to extract next.js data" from every
    connection. The page still has a VideoObject whose contentUrl is the public
    mp4 on Snapchat's CDN (measured 2026-11-30, home and VPS, no login).
    """
    if snapchat is None:
        try:
            from yt_dlp.extractor import snapchat
        except Exception:  # noqa: BLE001 - yt-dlp layout changed
            logger.warning("site fix snapchat: yt-dlp has no snapchat extractor; off")
            return False
    ie = getattr(snapchat, "SnapchatSpotlightIE", None)
    orig = getattr(ie, "_real_extract", None) if ie is not None else None
    if orig is None:
        logger.warning("site fix snapchat: SnapchatSpotlightIE layout changed; off")
        return False
    if getattr(orig, "_site_fix", False):
        return True
    from yt_dlp.utils import ExtractorError

    def _real_extract(self, url):
        try:
            return orig(self, url)
        except ExtractorError as e:
            if "next.js" not in str(e).lower():
                raise
        video_id = self._match_id(url)
        webpage = self._download_webpage(url, video_id)
        info = _json_ld_for(self, webpage, video_id)
        if not info.get("url"):
            raise ExtractorError("This Snapchat page has no video", expected=True)
        info.update(id=video_id, ext=info.get("ext") or "mp4")
        info["title"] = (info.get("title")
                         or self._og_search_title(webpage, default=None)
                         or (info.get("description") or "")[:100] or video_id)
        return info

    _real_extract._site_fix = True
    _real_extract._orig = orig  # what the canary test inspects
    ie._real_extract = _real_extract
    return True


def _video_objects(node):
    """Every schema.org VideoObject in a JSON-LD value (lists and @graph included)."""
    if isinstance(node, list):
        for x in node:
            yield from _video_objects(x)
    elif isinstance(node, dict):
        t = node.get("@type")
        if t == "VideoObject" or (isinstance(t, list) and "VideoObject" in t):
            yield node
        yield from _video_objects(node.get("@graph"))


def _json_ld_for(ie, webpage: str, video_id: str) -> dict:
    """
    The page's VideoObject as an info dict. With several on the page (related
    Spotlights), the one whose contentUrl/embedUrl/url names this video;
    otherwise the first, as yt-dlp's _search_json_ld would pick.
    """
    try:
        objs = [o for blob in ie._yield_json_ld(webpage, video_id, fatal=False, default=None) or []
                for o in _video_objects(blob)]
    except Exception:  # noqa: BLE001 - yt-dlp helper changed: fall back to its own pick
        objs = []
    mine = [o for o in objs
            if any(video_id in str(o.get(k) or "") for k in ("contentUrl", "embedUrl", "url"))]
    if mine or len(objs) > 1:
        return ie._json_ld((mine or objs)[0], video_id, fatal=False,
                           expected_type="VideoObject") or {}
    return ie._search_json_ld(webpage, video_id, expected_type="VideoObject", default={}) or {}


def install_all() -> dict[str, bool]:
    return {"tumblr": install_tumblr_fix(), "snapchat": install_snapchat_fix()}
