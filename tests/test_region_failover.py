"""
Region-proxy failover and media routing (pre-deploy review, 2026-11-30).

- Only a failure that is about the proxy benches it. A deleted or private
  post, an unsupported link or our own deadline says nothing about the proxy,
  and benching on those let a few bad links bench the whole free pool.
- Permanent content errors fail fast: trying more proxies costs metered page
  loads and the user's time for an answer that cannot change.
- The walk has a time budget inside the caller's cap.
- TikTok media never goes through the metered region proxy: the media comes
  from the cached extraction, directly from the CDN, or the job fails.
"""
from __future__ import annotations

import logging
import time

import pytest

import bot.services.downloader as dl
from bot.services import region_proxy as rp
from bot.utils import redact

URL = "https://www.tiktok.com/@u/video/7"


@pytest.fixture
def pool(tmp_path, monkeypatch):
    f = tmp_path / "rp.txt"
    f.write_text("".join(f"10.0.0.{i}:600{i}:u{i}:p{i}\n" for i in range(1, 7)), encoding="utf-8")
    rp._reset_for_tests(f, hosts=("tiktok.com",))
    monkeypatch.setattr(dl, "PROXY", "")
    monkeypatch.setattr(dl, "_cookie_jar_for_job", lambda: None)
    monkeypatch.setattr(dl, "_resolved_impersonate", lambda: None)
    with dl._META_CACHE_LOCK:
        dl._META_CACHE.clear()
    yield f
    rp._reset_for_tests(tmp_path / "none.txt", hosts=())
    with dl._META_CACHE_LOCK:
        dl._META_CACHE.clear()


class _YDL:
    calls: list = []
    message = ""
    on_call = None

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        _YDL.calls.append(self.opts.get("proxy"))
        if _YDL.on_call:
            _YDL.on_call()
        raise dl.yt_dlp.utils.DownloadError(_YDL.message)


def _walk(monkeypatch, message, url=URL):
    _YDL.calls, _YDL.message = [], message
    monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", _YDL)
    with pytest.raises(dl.yt_dlp.utils.DownloadError):
        dl._extract_info_sync(url)
    return list(_YDL.calls)


@pytest.mark.parametrize("message", [
    "ERROR: [TikTok] 7: Video not available, status code 10204",
    "ERROR: [TikTok] 7: Video not available, status code 10216",
    "ERROR: Unsupported URL: https://www.tiktok.com/",
    "ERROR: [TikTok] 7: This post is private",
    "ERROR: [TikTok] 7: This video has been removed",
])
def test_permanent_content_errors_fail_fast_without_benching(pool, monkeypatch, message):
    calls = _walk(monkeypatch, message)
    assert len(calls) == 1, calls
    assert rp._bad == {}


@pytest.mark.parametrize("message", [
    "ERROR: [TikTok] 7: Unable to download webpage: ProxyError('Unable to connect to proxy')",
    "ERROR: [TikTok] 7: Failed to perform, curl: (56) CONNECT tunnel failed, response 407",
    "ERROR: [TikTok] 7: Unable to download webpage: Tunnel connection failed: 403 Forbidden",
    "ERROR: [TikTok] 7: Unable to download webpage: [Errno 111] Connection refused",
    "ERROR: [TikTok] 7: Unable to download webpage: Connection reset by peer",
    "ERROR: [TikTok] 7: Unable to download webpage: The read operation timed out",
    "ERROR: [TikTok] 7: Socks5Error(1, 'general SOCKS server failure')",
    "ERROR: [TikTok] 7: TikTok is not available in India",
])
def test_proxy_failures_bench_and_stop_at_the_cap(pool, monkeypatch, message):
    calls = _walk(monkeypatch, message)
    assert len(calls) == dl.REGION_PROXY_ATTEMPTS and len(set(calls)) == len(calls)
    assert set(rp._bad) == set(calls)


def test_our_own_deadline_benches_nothing_and_stops(pool, monkeypatch):
    calls = _walk(monkeypatch, "ERROR: [TikTok] 7: Unable to download webpage: "
                               "timed out (job took too long)")
    assert len(calls) == 1 and rp._bad == {}


def test_cancel_benches_nothing_and_stops(pool, monkeypatch):
    calls = _walk(monkeypatch, "ERROR: [TikTok] 7: Unable to download webpage: Cancelled")
    assert len(calls) == 1 and rp._bad == {}


def test_a_post_level_block_walks_the_whole_pool_without_benching(pool, monkeypatch):
    calls = _walk(monkeypatch, "ERROR: [TikTok] 7: Your IP address is blocked from accessing this post")
    assert len(calls) == len(rp.proxies()) and rp._bad == {}


def test_an_unknown_failure_tries_others_but_benches_none(pool, monkeypatch):
    calls = _walk(monkeypatch, "ERROR: [TikTok] 7: Unable to extract universal data")
    assert len(calls) == dl.REGION_PROXY_ATTEMPTS and rp._bad == {}


def test_the_walk_stops_at_its_time_budget(pool, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(dl.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(dl, "EXTRACT_TIMEOUT", 45)  # budget 40 s
    _YDL.on_call = lambda: clock.__setitem__(0, clock[0] + 25)
    try:
        calls = _walk(monkeypatch, "ERROR: [TikTok] 7: Your IP address is blocked from accessing this post")
    finally:
        _YDL.on_call = None
    assert len(calls) == 2, calls


# ---------------------------------------------------------------- media route
INFO = {"_type": "video", "id": "7", "title": "t",
        "formats": [{"url": "https://v16.tiktokcdn.com/x.mp4", "format_id": "0", "ext": "mp4",
                     "vcodec": "h264", "height": 1024}]}


class _Reuse:
    """YoutubeDL stand-in: records every instance; reuse fails N times."""
    seen: list = []
    fail_reuse = 0

    def __init__(self, opts):
        self.opts = opts
        _Reuse.seen.append(dict(opts))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        raise AssertionError("the ladder must not run for a region-proxied host")

    def process_ie_result(self, info, download=True):
        if _Reuse.fail_reuse > 0:
            _Reuse.fail_reuse -= 1
            raise dl.yt_dlp.utils.DownloadError("ERROR: HTTP Error 403: Forbidden")
        return {**info, "ext": "mp4"}

    def prepare_filename(self, info):
        return "x.mp4"


@pytest.fixture
def media(pool, monkeypatch):
    extractions = []

    def fake_extract(url, job_id=""):
        extractions.append(url)
        info = dict(INFO)
        dl._meta_cache_put(url, info)
        return info

    _Reuse.seen, _Reuse.fail_reuse = [], 0
    monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", _Reuse)
    monkeypatch.setattr(dl, "_extract_info_sync", fake_extract)
    return extractions


def _download(url=URL):
    mgr = dl.DownloadManager.__new__(dl.DownloadManager)
    opts = {"proxy": rp.proxies()[0], "_region_proxy": True, "format": "b",
            "http_headers": {}}
    return mgr._extract_with_format_fallback(opts, url, "t", job_id="r1")


def _no_proxy_anywhere():
    return all("proxy" not in o and "_region_proxy" not in o for o in _Reuse.seen)


def test_no_cache_extracts_through_the_proxy_then_downloads_directly(media):
    info, _, _ = _download()
    assert info["title"] == "t" and media == [URL]
    assert _Reuse.seen and _no_proxy_anywhere()


def test_a_fresh_cache_entry_is_reused_without_extracting(media):
    dl._meta_cache_put(URL, dict(INFO))
    _download()
    assert media == [] and _no_proxy_anywhere()


def test_an_entry_older_than_the_meta_ttl_is_extracted_afresh(media):
    with dl._META_CACHE_LOCK:
        dl._META_CACHE[URL] = (time.time() - dl.META_CACHE_TTL - 5, dict(INFO))
    _download()
    assert media == [URL] and _no_proxy_anywhere()


def test_a_failed_reuse_extracts_once_more_and_retries(media):
    dl._meta_cache_put(URL, dict(INFO))
    _Reuse.fail_reuse = 1
    info, _, _ = _download()
    assert info["title"] == "t" and media == [URL] and _no_proxy_anywhere()


def test_the_media_is_never_proxied_even_when_reuse_keeps_failing(media):
    _Reuse.fail_reuse = 99
    with pytest.raises(dl.yt_dlp.utils.DownloadError) as ei:
        _download()
    assert len(media) == 1, "one fresh extraction, one retry of the reuse, then stop"
    assert _no_proxy_anywhere()
    out = dl.DownloadManager._friendly_error(str(ei.value))
    assert "TikTok" in out and "proxy" not in out.lower()


def test_an_extraction_error_reaches_the_user(media, monkeypatch):
    def blocked(url, job_id=""):
        raise dl.yt_dlp.utils.DownloadError(
            "ERROR: [TikTok] 7: Your IP address is blocked from accessing this post")

    monkeypatch.setattr(dl, "_extract_info_sync", blocked)
    with pytest.raises(dl.yt_dlp.utils.DownloadError, match="blocked"):
        _download()
    assert _Reuse.seen == []


# ------------------------------------------------------------------ redaction
def test_userinfo_is_redacted_from_free_text():
    s = "Unable to connect to proxy http://alice:p%3Aw@1.2.3.4:6001 and socks5://u:p@h:1/x"
    out = redact.secrets(s)
    assert "alice" not in out and "p%3Aw" not in out and "u:p@" not in out
    assert "//***@1.2.3.4:6001" in out and "//***@h:1/x" in out
    assert redact.secrets("https://www.tiktok.com/@user/video/1") == \
        "https://www.tiktok.com/@user/video/1", "a path's @ is not userinfo"


def test_withheld_error_log_carries_no_credentials(caplog):
    with caplog.at_level(logging.INFO, logger=dl.logger.name):
        dl.DownloadManager._friendly_error(
            "ERROR: [TikTok] 7: Unable to connect to proxy http://alice:pw1@1.2.3.4:6001")
    assert "pw1" not in caplog.text and "alice" not in caplog.text


def test_a_proxy_url_with_credentials_is_never_shown_to_the_user():
    # A hostname, not an IP: the internal-detail pattern alone would pass it.
    out = dl.DownloadManager._friendly_error(
        "ERROR: [TikTok] 7: Bad proxy http://alice:pw1@proxy.example.net:80 said no")
    assert "pw1" not in out and "alice" not in out


def test_a_cached_entry_whose_media_keeps_failing_gets_one_fresh_extraction(media):
    dl._meta_cache_put(URL, dict(INFO))
    _Reuse.fail_reuse = 99
    with pytest.raises(dl.yt_dlp.utils.DownloadError):
        _download()
    assert media == [URL] and _no_proxy_anywhere()


# ---------------------------------------------------- TikTok photo slideshows
# yt-dlp gives a slideshow as its soundtrack: audio-only formats (m4a/mp3, a
# few hundred KB) and no video. If those can't be fetched directly, the normal
# ladder may fetch them through the region proxy, as before; the images
# themselves come from the bot's own image path, which never used the proxy.
SLIDESHOW = {"_type": "video", "id": "8", "title": "s", "formats": [
    {"url": "https://sf16.tiktokcdn.com/a.m4a", "format_id": "audio", "ext": "m4a",
     "vcodec": "none", "acodec": "aac"}]}
VIDEO = {"_type": "video", "id": "9", "title": "v", "formats": [
    {"url": "https://v16.tiktokcdn.com/v.mp4", "format_id": "h264", "ext": "mp4",
     "vcodec": "h264", "acodec": "aac", "height": 1024}]}


class _Ladder(_Reuse):
    ladder: list = []
    write_bytes = 300_000  # a slideshow soundtrack

    def extract_info(self, url, download=False):
        _Ladder.ladder.append(dict(self.opts))
        out = self.opts.get("outtmpl")
        if out and _Ladder.write_bytes:
            from pathlib import Path
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            (Path(out).parent / "s.m4a").write_bytes(b"x" * _Ladder.write_bytes)
        return {"id": "8", "title": "s", "ext": "m4a"}


@pytest.fixture
def slideshow_or_video(pool, monkeypatch, tmp_path):
    state = {"outtmpl": str(tmp_path / "job" / "%(title)s.%(ext)s")}

    def use(info, *, cache=True):
        def fake_extract(url, job_id=""):
            if cache and info is not None:
                dl._meta_cache_put(url, dict(info))
            return info
        monkeypatch.setattr(dl, "_extract_info_sync", fake_extract)
        _Reuse.seen, _Reuse.fail_reuse, _Ladder.ladder = [], 99, []
        _Ladder.write_bytes = 300_000
        monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", _Ladder)
        return state
    return use


def _download_to(outtmpl):
    mgr = dl.DownloadManager.__new__(dl.DownloadManager)
    opts = {"proxy": rp.proxies()[0], "_region_proxy": True, "format": "b",
            "http_headers": {}, "outtmpl": outtmpl}
    return mgr._extract_with_format_fallback(opts, URL, "t", job_id="r2")


def _proxied_ladder():
    return [o for o in _Ladder.ladder if o.get("proxy")]


def test_a_slideshow_whose_audio_cannot_be_reused_goes_through_the_capped_ladder(
        slideshow_or_video):
    st = slideshow_or_video(SLIDESHOW)
    info, _, _ = _download_to(st["outtmpl"])
    assert info["title"] == "s"
    lad = _proxied_ladder()
    assert lad and lad[0]["proxy"] in rp.proxies()
    assert lad[0]["max_filesize"] == dl.REGION_PROXY_MEDIA_CAP_BYTES


def test_a_photo_post_without_formats_but_with_images_may_use_the_ladder(slideshow_or_video):
    photos = {"_type": "video", "id": "8", "title": "p", "formats": [],
              "thumbnails": [{"url": "https://p16.tiktokcdn.com/1.jpg"}]}
    st = slideshow_or_video(photos)
    _download_to(st["outtmpl"])
    assert _proxied_ladder() and _proxied_ladder()[0]["max_filesize"] == dl.REGION_PROXY_MEDIA_CAP_BYTES


@pytest.mark.parametrize("info", [
    VIDEO,                                                                 # real video
    {"_type": "video", "id": "9", "title": "x",                            # vcodec missing
     "formats": [{"url": "https://v16.tiktokcdn.com/v.mp4", "ext": "mp4"}]},
    {"_type": "video", "id": "9", "title": "x", "formats": [               # one unknown
        {"url": "https://a/a.m4a", "vcodec": "none"}, {"url": "https://v/v.mp4"}]},
    {"_type": "playlist", "id": "9", "title": "x",                         # entries: unknown
     "entries": [VIDEO], "thumbnails": [{"url": "https://p/1.jpg"}]},
    {"_type": "video", "id": "9", "title": "x", "formats": [],             # a bare url
     "url": "https://v16.tiktokcdn.com/v.mp4", "thumbnails": [{"url": "https://p/1.jpg"}]},
    None,                                                                  # nothing returned
])
def test_anything_not_positively_videoless_fails_closed(slideshow_or_video, info):
    st = slideshow_or_video(info)
    with pytest.raises(dl.yt_dlp.utils.DownloadError):
        _download_to(st["outtmpl"])
    assert _proxied_ladder() == []


def test_the_returned_extraction_decides_not_a_cache_reread(slideshow_or_video):
    # The extraction says video; an empty or evicted cache must not read as
    # "no video formats" and open the proxied ladder.
    st = slideshow_or_video(VIDEO, cache=False)
    with pytest.raises(dl.yt_dlp.utils.DownloadError):
        _download_to(st["outtmpl"])
    assert _proxied_ladder() == []


def test_an_extraction_failure_fails_closed(slideshow_or_video, monkeypatch):
    st = slideshow_or_video(SLIDESHOW)
    dl._meta_cache_put(URL, dict(SLIDESHOW))  # a cached entry whose reuse fails

    def broken(url, job_id=""):
        raise dl.yt_dlp.utils.DownloadError("ERROR: [TikTok] 7: Unable to extract universal data")

    monkeypatch.setattr(dl, "_extract_info_sync", broken)
    with pytest.raises(dl.yt_dlp.utils.DownloadError, match="universal data"):
        _download_to(st["outtmpl"])
    assert _proxied_ladder() == []


def test_a_tripped_size_cap_says_so(slideshow_or_video):
    st = slideshow_or_video(SLIDESHOW)
    _Ladder.write_bytes = 0  # max_filesize: yt-dlp skipped the file
    with pytest.raises(dl.yt_dlp.utils.DownloadError) as ei:
        _download_to(st["outtmpl"])
    out = dl.DownloadManager._friendly_error(str(ei.value))
    assert "MB" in out and "proxy" not in out.lower()


def test_the_cap_refuses_a_known_large_file_before_any_byte(slideshow_or_video):
    st = slideshow_or_video(SLIDESHOW)
    _download_to(st["outtmpl"])
    mf = _proxied_ladder()[0]["match_filter"]
    with pytest.raises(dl.JobRefused):
        mf({"filesize": dl.REGION_PROXY_MEDIA_CAP_BYTES + 1, "url": "https://a/a.m4a"})


def test_videoless_needs_positive_evidence():
    assert dl._positively_videoless(SLIDESHOW)
    assert not dl._positively_videoless(VIDEO)
    assert not dl._positively_videoless(None)
    assert not dl._positively_videoless({"formats": [{"url": "x"}]})
    assert not dl._positively_videoless({"formats": []})  # nothing to show for it


# ------------------------------------------- tracebacks in the download handler
@pytest.mark.parametrize("exc", [
    lambda: dl.yt_dlp.utils.DownloadError(
        "ERROR: [TikTok] 7: Unable to download: ProxyError(http://alice:pw1@p.example.net:80)"),
    lambda: RuntimeError("proxy http://alice:pw1@p.example.net:80 broke"),
])
def test_download_failure_tracebacks_carry_no_credentials(monkeypatch, tmp_path, caplog, exc):
    monkeypatch.setattr(dl, "TEMP_DIR", tmp_path)
    mgr = dl.DownloadManager()

    def boom(*a, **k):
        raise exc()

    monkeypatch.setattr(mgr, "_extract_with_format_fallback", boom)
    with caplog.at_level(logging.DEBUG):
        res = mgr._download_sync(url="https://vimeo.com/1", mode="video", quality="720",
                                 subtitle_lang=None, audio_format="mp3", title_hint="t",
                                 progress_cb=None, loop=None)
    assert res.success is False
    text = "\n".join(r.getMessage() + "\n" + (logging.Formatter().formatException(r.exc_info)
                                               if r.exc_info else "") for r in caplog.records)
    assert "Traceback" in text, "the traceback itself must still be logged"
    assert "pw1" not in text and "alice" not in text
    assert "pw1" not in (res.error or "")
