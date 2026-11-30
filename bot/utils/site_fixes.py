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


def install_all() -> dict[str, bool]:
    return {"tumblr": install_tumblr_fix()}
