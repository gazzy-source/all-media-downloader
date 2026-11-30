"""
TikTok serves India's 2020 ban notice to every Indian connection (the VM, its
WARP exit and the owner's home). Pages for REGION_PROXY_HOSTS are fetched
through a proxy outside India, and the media itself is downloaded directly:
measured 2026-11-30, the CDN answers 206 video/mp4 from India, so the proxy
only carries the page request and the 1 GB/month free plan lasts.
"""
from __future__ import annotations

import pytest

from bot.services import region_proxy as rp


@pytest.fixture
def plist(tmp_path, monkeypatch):
    f = tmp_path / "region_proxies.txt"
    f.write_text("1.2.3.4:6001:alice:pw1\n\n# comment\n"
                 "http://bob:pw2@5.6.7.8:6002\n5.6.7.9:6003:carol:p:w3\nbad line\n",
                 encoding="utf-8")
    rp._reset_for_tests(f, hosts=("tiktok.com",))
    yield f
    rp._reset_for_tests(tmp_path / "none.txt", hosts=())


def test_parses_webshare_lines_and_urls(plist):
    assert rp.proxies() == [
        "http://alice:pw1@1.2.3.4:6001",
        "http://bob:pw2@5.6.7.8:6002",
        "http://carol:p%3Aw3@5.6.7.9:6003",  # a colon in the password is escaped
    ]


@pytest.mark.parametrize("host,routed", [
    ("www.tiktok.com", True), ("tiktok.com", True), ("vm.tiktok.com", True),
    ("nottiktok.com", False), ("tiktok.com.evil.example", False), ("www.youtube.com", False),
])
def test_only_listed_hosts_are_routed(plist, host, routed):
    assert (rp.for_host(host) is not None) is routed


def test_rotates_and_skips_a_benched_proxy(plist, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(rp.time, "monotonic", lambda: now[0])
    seen = [rp.for_host("www.tiktok.com") for _ in range(3)]
    assert len(set(seen)) == 3
    rp.mark_bad(seen[0])
    assert seen[0] not in {rp.for_host("www.tiktok.com") for _ in range(4)}
    now[0] += rp.BENCH_SECONDS + 1
    assert seen[0] in {rp.for_host("www.tiktok.com") for _ in range(3)}


def test_all_benched_still_returns_one(plist):
    for p in rp.proxies():
        rp.mark_bad(p)
    assert rp.for_host("www.tiktok.com") in rp.proxies()


def test_no_file_means_off(tmp_path):
    rp._reset_for_tests(tmp_path / "missing.txt", hosts=("tiktok.com",))
    assert rp.for_host("www.tiktok.com") is None and not rp.enabled()


def test_proxy_never_logged_with_credentials(plist):
    shown = rp.label(rp.proxies()[0])
    assert "pw1" not in shown and "alice" not in shown and "1.2.3.4" not in shown


def test_base_opts_route_tiktok_through_a_region_proxy(plist, monkeypatch):
    import bot.services.downloader as dl

    monkeypatch.setattr(dl, "PROXY", "")
    opts = dl._base_opts(host="www.tiktok.com")
    assert opts["proxy"] in rp.proxies() and opts["_region_proxy"] is True
    assert "_region_proxy" not in dl._base_opts(host="www.instagram.com")


class _FakeYDL:
    seen: list = []
    fail_proxy: str | None = None

    def __init__(self, opts):
        self.opts = opts
        _FakeYDL.seen.append(dict(opts))

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        import bot.services.downloader as dl

        if self.opts.get("proxy") == _FakeYDL.fail_proxy:
            raise dl.yt_dlp.utils.DownloadError("ERROR: [TikTok] 1: Unexpected response")
        return {"id": "1", "title": "t", "formats": [{"url": "https://cdn/x.mp4", "format_id": "0"}]}

    def process_ie_result(self, info, download=True):
        return {**info, "ext": "mp4"}

    def prepare_filename(self, info):
        return "x.mp4"


def test_media_is_downloaded_without_the_proxy(plist, monkeypatch):
    import bot.services.downloader as dl

    _FakeYDL.seen = []
    monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", _FakeYDL)
    monkeypatch.setattr(dl, "_meta_cache_get", lambda url, max_age=None: {
        "_type": "video", "title": "t", "formats": [{"url": "https://cdn/x.mp4", "format_id": "0"}]})
    mgr = dl.DownloadManager.__new__(dl.DownloadManager)
    out = mgr._download_from_analysis(
        {"proxy": rp.proxies()[0], "_region_proxy": True, "http_headers": {}},
        "https://www.tiktok.com/@u/video/1", "t", "b")
    assert out is not None
    assert "proxy" not in _FakeYDL.seen[-1] and "_region_proxy" not in _FakeYDL.seen[-1]


def test_a_failing_proxy_fails_over_to_the_next(plist, monkeypatch):
    import bot.services.downloader as dl

    _FakeYDL.seen = []
    monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", _FakeYDL)
    monkeypatch.setattr(dl, "PROXY", "")
    monkeypatch.setattr(dl, "_cookie_jar_for_job", lambda: None)
    monkeypatch.setattr(dl, "_resolved_impersonate", lambda: None)
    first = rp.proxies()[0]
    _FakeYDL.fail_proxy = first
    monkeypatch.setattr(rp, "for_host", (lambda it: lambda host, exclude=None: next(it))(iter([first, rp.proxies()[1]])))
    try:
        info = dl._extract_info_sync("https://www.tiktok.com/@u/video/failover")
    finally:
        _FakeYDL.fail_proxy = None
    assert info["title"] == "t"
    assert [o.get("proxy") for o in _FakeYDL.seen] == [first, rp.proxies()[1]]


def test_tries_up_to_three_proxies_then_gives_up(plist, monkeypatch):
    import bot.services.downloader as dl

    calls = []

    class Blocked(_FakeYDL):
        def extract_info(self, url, download=False):
            calls.append(self.opts.get("proxy"))
            raise dl.yt_dlp.utils.DownloadError(
                "ERROR: [TikTok] 1: Your IP address is blocked from accessing this post")

    monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", Blocked)
    monkeypatch.setattr(dl, "PROXY", "")
    monkeypatch.setattr(dl, "_cookie_jar_for_job", lambda: None)
    monkeypatch.setattr(dl, "_resolved_impersonate", lambda: None)
    with pytest.raises(dl.yt_dlp.utils.DownloadError, match="blocked"):
        dl._extract_info_sync("https://www.tiktok.com/@u/video/blocked")
    assert len(calls) == min(dl.REGION_PROXY_ATTEMPTS, len(rp.proxies())) and len(set(calls)) == len(calls)


def test_a_post_level_block_benches_no_proxy(plist, monkeypatch):
    import bot.services.downloader as dl

    class Blocked(_FakeYDL):
        def extract_info(self, url, download=False):
            raise dl.yt_dlp.utils.DownloadError(
                "ERROR: [TikTok] 1: Your IP address is blocked from accessing this post")

    monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", Blocked)
    monkeypatch.setattr(dl, "PROXY", "")
    monkeypatch.setattr(dl, "_cookie_jar_for_job", lambda: None)
    monkeypatch.setattr(dl, "_resolved_impersonate", lambda: None)
    with pytest.raises(dl.yt_dlp.utils.DownloadError):
        dl._extract_info_sync("https://www.tiktok.com/@u/video/postblock")
    assert rp._bad == {}, "the proxies are healthy; the post is region-locked"


def test_post_block_message():
    import bot.services.downloader as dl

    out = dl.DownloadManager._friendly_error(
        "ERROR: [TikTok] 1: Your IP address is blocked from accessing this post")
    assert "TikTok" in out and "IP address" not in out


def test_post_block_walks_the_pool_but_proxy_failures_stop_at_the_cap(tmp_path, monkeypatch):
    import bot.services.downloader as dl

    f = tmp_path / "six.txt"
    f.write_text("".join(f"10.0.0.{i}:600{i}:u{i}:p{i}\n" for i in range(1, 7)), encoding="utf-8")
    rp._reset_for_tests(f, hosts=("tiktok.com",))
    monkeypatch.setattr(dl, "PROXY", "")
    monkeypatch.setattr(dl, "_cookie_jar_for_job", lambda: None)
    monkeypatch.setattr(dl, "_resolved_impersonate", lambda: None)

    def run(message):
        calls = []

        class Failing(_FakeYDL):
            def extract_info(self, url, download=False):
                calls.append(self.opts.get("proxy"))
                raise dl.yt_dlp.utils.DownloadError(message)

        monkeypatch.setattr(dl.yt_dlp, "YoutubeDL", Failing)
        rp._bad.clear()
        with pytest.raises(dl.yt_dlp.utils.DownloadError):
            dl._extract_info_sync(f"https://www.tiktok.com/@u/video/{len(message)}")
        return calls

    assert len(run("ERROR: [TikTok] 1: Your IP address is blocked from accessing this post")) == 6
    assert len(run("ERROR: [TikTok] 1: Unable to connect to proxy")) == dl.REGION_PROXY_ATTEMPTS == 4
    rp._reset_for_tests(tmp_path / "none.txt", hosts=())


@pytest.mark.parametrize("netloc,routed", [
    ("x.tiktok.com:1@attacker.example", False),   # userinfo must not decide the route
    ("www.tiktok.com@attacker.example", False),
    ("attacker.example@www.tiktok.com", True),    # the real host is tiktok
    ("user:pw@www.tiktok.com:443", True),
    ("WWW.TIKTOK.COM", True),
    ("[::1]:80", False),
])
def test_routing_uses_the_real_hostname(plist, netloc, routed):
    assert (rp.for_host(netloc) is not None) is routed


@pytest.mark.parametrize("netloc,proxied", [
    ("www.youtube.com", True), ("youtu.be", True), ("music.youtube.com", True),
    ("youtube.com@attacker.example", False), ("notyoutube.com.example", False),
    ("attacker.example@www.youtube.com", True), ("www.instagram.com", False),
])
def test_warp_routing_uses_the_real_hostname(monkeypatch, netloc, proxied):
    import bot.services.downloader as dl

    monkeypatch.setattr(dl, "PROXY_HOSTS", ("youtube.com", "youtu.be", "music.youtube.com"))
    assert dl._should_proxy(netloc) is proxied
