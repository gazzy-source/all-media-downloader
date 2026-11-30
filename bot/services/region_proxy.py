"""
Proxies outside the server's country, for sites that geo-block it.

TikTok answers every Indian connection with India's 2020 ban notice: the VM,
its WARP exit (Mumbai) and the owner's home connection alike. Pages of
REGION_PROXY_HOSTS are therefore fetched through one of the proxies listed in
REGION_PROXIES_FILE (Webshare's host:port:user:pass lines, or proxy URLs),
rotating, with a failing proxy benched for a while. The media itself is
downloaded directly (see downloader._download_from_analysis): measured
2026-11-30, TikTok's CDN serves video/mp4 to India, so a proxy only carries
the page request and a 1 GB/month free plan lasts.

The file holds credentials: it lives in data/ on the server, never in git,
and proxies are only ever logged as a short hash.
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import os
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from bot.config import DATA_DIR

logger = logging.getLogger(__name__)

BENCH_SECONDS = 600  # a proxy that failed sits out this long

_PATH = Path(os.getenv("REGION_PROXIES_FILE") or DATA_DIR / "region_proxies.txt")
_HOSTS: tuple[str, ...] = tuple(
    h.strip().lower().lstrip(".") for h in
    os.getenv("REGION_PROXY_HOSTS", "tiktok.com").split(",") if h.strip())

_lock = threading.Lock()
_cache: dict = {"mtime": None, "list": []}
_bad: dict[str, float] = {}
_turn = itertools.count()


def _parse(line: str) -> str | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if "://" in line:
        return line
    parts = line.split(":")
    if len(parts) < 4 or not parts[1].isdigit():
        return None
    host, port, user, pw = parts[0], parts[1], parts[2], ":".join(parts[3:])
    return f"http://{quote(user, safe='')}:{quote(pw, safe='')}@{host}:{port}"


def proxies() -> list[str]:
    """The configured proxies (re-read when the file changes)."""
    try:
        mtime = _PATH.stat().st_mtime
    except OSError:
        return []
    with _lock:
        if _cache["mtime"] != mtime:
            try:
                lines = _PATH.read_text(encoding="utf-8").splitlines()
            except OSError:
                return []
            _cache.update(mtime=mtime, list=[p for p in map(_parse, lines) if p])
            logger.info("region proxies: %s loaded for %s", len(_cache["list"]), ",".join(_HOSTS))
        return list(_cache["list"])


def enabled() -> bool:
    return bool(_HOSTS) and bool(proxies())


def _routed(host: str) -> bool:
    """
    Whether `host` (a hostname or a URL's netloc) is routed. Decided on the real
    hostname: a netloc can carry userinfo, and "x.tiktok.com:1@attacker.example"
    must not send the request to attacker.example through the metered proxy.
    """
    h = (urlsplit("//" + (host or "")).hostname or "").lower()
    return any(h == d or h.endswith("." + d) for d in _HOSTS)


def for_host(host: str, exclude: set | None = None) -> str | None:
    """
    A proxy for `host`, or None when it isn't routed or none is configured.
    With `exclude`, only an untried one (None once every proxy was tried).
    """
    if not _routed(host):
        return None
    pool = [p for p in proxies() if not exclude or p not in exclude]
    if not pool:
        return None
    now = time.monotonic()
    with _lock:
        healthy = [p for p in pool if _bad.get(p, 0) <= now] or pool
        return healthy[next(_turn) % len(healthy)]


def mark_bad(proxy: str | None) -> None:
    if proxy:
        with _lock:
            _bad[proxy] = time.monotonic() + BENCH_SECONDS
        logger.warning("region proxy %s benched for %ss", label(proxy), BENCH_SECONDS)


def label(proxy: str) -> str:
    """A loggable name for a proxy: never its host or credentials."""
    return "p-" + hashlib.sha256(proxy.encode()).hexdigest()[:8]


def _reset_for_tests(path: Path, *, hosts: tuple[str, ...]) -> None:
    global _PATH, _HOSTS
    with _lock:
        _PATH, _HOSTS = Path(path), tuple(hosts)
        _cache.update(mtime=None, list=[])
        _bad.clear()
