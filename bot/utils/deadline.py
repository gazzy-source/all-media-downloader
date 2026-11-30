"""
A wall-clock limit (and a cancel switch) for blocking network work in a
worker thread.

yt-dlp's socket_timeout bounds each READ, not the whole job: a server that
drips one byte every few seconds kept an extraction going for hours, and
asyncio.wait_for in the handlers only stops the await — the thread runs on,
holding a worker. Four such links froze "Reading link…" for every user.

`with deadline(seconds, cancel=event):` makes every socket read in THIS thread
raise DeadlineExceeded once the time is up or the event is set. Other threads
(the event loop, Telegram, other jobs) are untouched: the check is a
thread-local lookup, nothing more.

Three paths around Python's own sockets are bounded too, by install_*()
below: yt-dlp's HLS/DASH fragment threads inherit the job's limits, libcurl
(impersonated requests) gets the time left as its total timeout and its
connected address is checked, and an ffmpeg child is killed at the deadline
or on Cancel.
"""

from __future__ import annotations

import concurrent.futures
import logging
import os
import socket
import ssl
import subprocess
import threading
import time
import types
from contextlib import contextmanager
from typing import Iterator

_local = threading.local()
logger = logging.getLogger(__name__)


class DeadlineExceeded(TimeoutError):
    pass


def check() -> None:
    """Raise if this thread's deadline has passed or its job was cancelled."""
    d = getattr(_local, "d", None)
    if d is None:
        return
    until, cancel = d
    if cancel is not None and cancel.is_set():
        raise DeadlineExceeded("Cancelled")
    if time.monotonic() > until:
        raise DeadlineExceeded("timed out (job took too long)")


def remaining() -> float | None:
    """Seconds left on this thread's deadline, or None outside one."""
    d = getattr(_local, "d", None)
    return None if d is None else max(0.0, d[0] - time.monotonic())


@contextmanager
def deadline(seconds: float, cancel: threading.Event | None = None) -> Iterator[None]:
    prev = getattr(_local, "d", None)
    until = time.monotonic() + seconds
    if prev is not None:
        until = min(until, prev[0])  # a nested limit can only be tighter
        cancel = cancel or prev[1]
    _local.d = (until, cancel)
    try:
        yield
    finally:
        _local.d = prev


class PrivateAddressRefused(ConnectionRefusedError):
    """A download thread tried to connect to a non-public address."""


@contextmanager
def public_only(allowed: set[tuple[str, int]] | frozenset = frozenset()) -> Iterator[None]:
    """
    Within this block, every socket connect in THIS thread must go to a
    public address (or to one of `allowed`: the local proxy, the PO-token
    provider). The up-front URL check only sees the first URL; a public page
    could still redirect yt-dlp to 127.0.0.1 or 169.254.169.254, or list
    private hosts as HLS/DASH segments. The connected address can't lie.

    Python sockets (this thread, and yt-dlp's fragment threads it starts),
    plus the address libcurl connected to (checked after the request was
    sent, so it stops the body, not the request). ffmpeg, a redirect hop and
    anything behind the SOCKS proxy are covered by the host egress firewall
    (deploy/mediabot-egress.sh), which production requires.
    """
    prev = getattr(_local, "public", None)
    _local.public = frozenset(allowed)
    try:
        yield
    finally:
        _local.public = prev


def _check_address(address) -> None:
    allowed = getattr(_local, "public", None)
    if allowed is None or not isinstance(address, tuple) or len(address) < 2:
        return
    host, port = str(address[0]), address[1]
    if (host, port) in allowed:
        return
    import ipaddress

    try:
        ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return  # a name: Python resolves it itself, rarely used; the firewall still applies
    from bot.utils.safe_fetch import UnsafeURLError, _require_global

    try:
        _require_global(host, host)
    except UnsafeURLError as e:
        raise PrivateAddressRefused(str(e)) from None


def _parse_family(raw: str | None) -> str:
    """PROXY_IP_FAMILY: "auto" (prefer IPv6), "6" or "4"; anything else is auto."""
    v = (raw or "").strip().lower().removeprefix("ipv")
    return v if v in ("4", "6") else "auto"


# Which address family the SOCKS guard hands the proxy. Through WARP the exit
# IP follows it: an IPv4 literal leaves over WARP's IPv4 exit, an IPv6 one
# over its IPv6 exit. Measured 2026-11-29: YouTube walled WARP's IPv4 exit for
# every cookieless client while the IPv6 exit passed in 2.6-4.6 s — and this
# box has no IPv6 of its own, so the OS orders IPv4 first. Set 4 for a proxy
# that cannot reach IPv6.
_PROXY_FAMILY = _parse_family(os.getenv("PROXY_IP_FAMILY"))

# When a SOCKS connect to an IPv6 literal fails (WARP's IPv6 exit is down),
# IPv6 sits out this long process-wide and the guard hands out IPv4 instead,
# so the callers' existing retries reconnect without an operator.
V6_BENCH_SECONDS = 600
_v6_lock = threading.Lock()
_v6_bad_until = 0.0


def _v6_benched() -> bool:
    return time.monotonic() < _v6_bad_until


def _bench_v6(reason: object) -> None:
    global _v6_bad_until
    with _v6_lock:
        was = _v6_benched()
        _v6_bad_until = time.monotonic() + V6_BENCH_SECONDS
    if not was:
        logger.warning("SOCKS connect over IPv6 failed (%s): using IPv4 for %ss",
                       type(reason).__name__, V6_BENCH_SECONDS)


# SOCKS5 replies that mean "I can't reach that address": general failure,
# network unreachable, host unreachable, address type not supported. Not 5
# (that destination refused), 2 (ruleset) or the auth codes: about the proxy
# or the one host, not about IPv6.
_V6_UNREACHABLE_CODES = frozenset({0x01, 0x03, 0x04, 0x08})


def _ipv6_unreachable(e: OSError) -> bool:
    """A SOCKS5 reply, after the handshake, that the destination is out of reach."""
    try:
        from yt_dlp.socks import Socks5Error
    except Exception:  # noqa: BLE001 - layout changed: never bench on a guess
        return False
    return isinstance(e, Socks5Error) and e.errno in _V6_UNREACHABLE_CODES


def _reset_v6_for_tests() -> None:
    global _v6_bad_until
    with _v6_lock:
        _v6_bad_until = 0.0


def _resolve_all(host: str, port) -> list[str]:
    """Every address of `host`, IPv6 included even when the OS ranks it last."""
    addrs = [i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    if _PROXY_FAMILY != "4" and not any(":" in a for a in addrs):
        try:  # an IPv4-only box may leave AAAA answers out of the plain lookup
            addrs += [i[4][0] for i in socket.getaddrinfo(
                host, port, socket.AF_INET6, socket.SOCK_STREAM)]
        except OSError:
            pass
    return list(dict.fromkeys(str(a) for a in addrs))


def check_destination(address, *, prefer_v4: bool = False):
    """
    The FINAL destination of a proxied connection (yt-dlp's SOCKS socket):
    the plain connect only sees the proxy, which is allowed, so a redirect to
    a private address through the proxy went unchecked. A host name is
    resolved here, every address must be public, and a checked IP literal is
    returned so the proxy cannot re-resolve the name (DNS rebinding) — IPv6
    first unless PROXY_IP_FAMILY=4 (see _PROXY_FAMILY), `prefer_v4` is set
    (a SOCKS4 proxy) or IPv6 is benched after a failed connect.
    Fails closed: a guarded thread never sends an unchecked name.
    """
    allowed = getattr(_local, "public", None)
    if allowed is None or not isinstance(address, tuple) or len(address) < 2:
        return address
    host, port = str(address[0]), address[1]
    from bot.utils.safe_fetch import UnsafeURLError, _require_global

    import ipaddress

    try:
        ipaddress.ip_address(host.split("%")[0])
        addrs = [host]
    except ValueError:
        try:
            addrs = _resolve_all(host, port)
        except OSError as e:
            raise PrivateAddressRefused(f"{host}: does not resolve ({e})") from None
        if not addrs:
            raise PrivateAddressRefused(f"{host}: no addresses")
    try:
        for a in addrs:
            _require_global(str(a), host)
    except UnsafeURLError as e:
        raise PrivateAddressRefused(str(e)) from None
    v6 = [a for a in addrs if ":" in a]
    v4 = [a for a in addrs if ":" not in a]
    v4_first = prefer_v4 or _PROXY_FAMILY == "4" or _v6_benched()
    ordered = (v4 + v6) if v4_first else (v6 + v4)
    return (ordered[0], port, *address[2:])


def install_socks_guard(socks=None) -> bool:
    """Idempotent: check the real destination in yt-dlp's SOCKS connect/connect_ex."""
    if socks is None:
        try:
            from yt_dlp import socks
        except Exception:  # noqa: BLE001 - yt-dlp layout changed: the firewall still applies
            logger.warning("yt-dlp socks module not found: SOCKS destinations are unchecked")
            return False
    sockssocket = getattr(socks, "sockssocket", None)
    if sockssocket is None or any(getattr(sockssocket, n, None) is None
                                  for n in ("connect", "connect_ex")):
        logger.warning("yt-dlp sockssocket changed: SOCKS destinations are unchecked")
        return False
    for name in ("connect", "connect_ex"):
        orig = getattr(sockssocket, name)
        if getattr(orig, "_dest_guard", False):
            continue

        def guarded(self, address, _orig=orig):
            proxy = getattr(self, "_proxy", None)
            # SOCKS4/4a has no IPv6 address type.
            socks4 = proxy is not None and getattr(proxy, "type", None) in (0, 1)
            dest = check_destination(address, prefer_v4=socks4)
            v6 = isinstance(dest, tuple) and bool(dest) and ":" in str(dest[0])
            try:
                return _orig(self, dest)
            except OSError as e:
                # Only the proxy's own reply after a good handshake says the
                # IPv6 destination is out of reach. A refused or hung proxy
                # (127.0.0.1:40000 down), our own deadline, or a connect_ex
                # errno (the proxy connect, before any handshake) does not.
                if v6 and _ipv6_unreachable(e):
                    _bench_v6(e)
                raise

        guarded._dest_guard = True
        guarded.__name__ = name
        setattr(sockssocket, name, guarded)
    return True


def _guarded(orig):
    if getattr(orig, "__name__", "") == "connect":
        def method(self, *args, **kwargs):
            check()
            if args:
                _check_address(args[0])
            return orig(self, *args, **kwargs)
    else:
        def method(self, *args, **kwargs):
            check()
            return orig(self, *args, **kwargs)

    method.__name__ = getattr(orig, "__name__", "recv")
    method._deadline_guard = True
    return method


class _InheritingPool(concurrent.futures.ThreadPoolExecutor):
    """A pool whose tasks run with the submitting thread's deadline, cancel and address guard."""

    def submit(self, fn, /, *args, **kwargs):
        d, public = getattr(_local, "d", None), getattr(_local, "public", None)
        if d is None and public is None:
            return super().submit(fn, *args, **kwargs)

        def run():
            prev = getattr(_local, "d", None), getattr(_local, "public", None)
            _local.d, _local.public = d, public
            try:
                return fn(*args, **kwargs)
            finally:
                _local.d, _local.public = prev

        return super().submit(run)


def install_fragment_guard(fragment=None) -> bool:
    """
    Idempotent: yt-dlp's HLS/DASH fragment workers (concurrent_fragment_downloads)
    are new threads with no thread-locals, so a public manifest listing
    private segments was fetched unchecked and with no deadline. Only the
    fragment downloader's pools inherit; every other thread is untouched.
    """
    if fragment is None:
        try:
            from yt_dlp.downloader import fragment
        except Exception:  # noqa: BLE001 - yt-dlp layout changed: the firewall still applies
            logger.warning("yt-dlp fragment module not found: fragment threads are unguarded")
            return False
    current = getattr(fragment, "concurrent", None)
    if getattr(current, "_deadline_guard", False):
        return True
    if getattr(getattr(current, "futures", None), "ThreadPoolExecutor", None) is None:
        logger.warning("yt-dlp fragment module changed: fragment threads are unguarded")
        return False
    # Only the names fragment.py uses (a canary test checks the list).
    futures = types.SimpleNamespace(ThreadPoolExecutor=_InheritingPool,
                                    TimeoutError=concurrent.futures.TimeoutError)
    fragment.concurrent = types.SimpleNamespace(futures=futures, _deadline_guard=True)
    return True


def install_curl_guard(cr=None) -> bool:
    """
    Idempotent. libcurl (yt-dlp's impersonation backend) does its own DNS,
    connects and redirects, and a streamed transfer has only a 1 byte/s
    low-speed limit: a server dripping 2 bytes a second held a worker
    forever. Within a deadline, each request gets the time left as its
    total timeout; within public_only, a response from a private address is
    refused before its body is used.
    """
    if cr is None:
        try:
            from curl_cffi import requests as cr
        except Exception:  # noqa: BLE001 - curl_cffi absent: yt-dlp uses Python sockets
            logger.warning("curl_cffi not importable: curl guard off")
            return False
    try:
        from curl_cffi.const import CurlOpt
        timeout_opt = CurlOpt.TIMEOUT_MS
    except Exception:  # noqa: BLE001
        timeout_opt = None
    session = getattr(cr, "Session", None)
    orig = getattr(session, "request", None)
    error = getattr(cr, "RequestsError", None)
    if orig is None or error is None or timeout_opt is None:
        logger.warning("curl_cffi layout changed: curl requests are unbounded and unchecked")
        return False
    if getattr(orig, "_deadline_guard", False):
        return True

    def request(self, *args, **kwargs):
        left = remaining()
        if left is not None:
            check()
            # Copied into the streaming handle (duphandle); a non-stream
            # request sets its own, shorter TIMEOUT_MS.
            self.curl.setopt(timeout_opt, max(1000, int(left * 1000)))
        rsp = orig(self, *args, **kwargs)
        if getattr(_local, "public", None) is not None:
            ip = getattr(rsp, "primary_ip", "") or ""
            if ip:
                try:
                    _check_address((ip, getattr(rsp, "primary_port", 0)))
                except PrivateAddressRefused as e:
                    try:
                        rsp.close()
                    except Exception:  # noqa: BLE001
                        pass
                    raise error(f"refused: {e}") from None
        return rsp

    request._deadline_guard = True
    request.__name__ = "request"
    session.request = request
    return True


def install_ffmpeg_guard(external=None) -> bool:
    """
    Idempotent: yt-dlp waits for an ffmpeg download (live or delegated HLS,
    DASH, RTMP) with a bare proc.wait(), and ffmpeg reports no progress until
    it exits, so the byte cap, DOWNLOAD_MAX_SECONDS and Cancel never fired.
    Within a deadline the wait polls it; when it is up, ffmpeg is killed and
    DeadlineExceeded propagates (yt-dlp's own handler then cleans up).
    """
    if external is None:
        try:
            from yt_dlp.downloader import external
        except Exception:  # noqa: BLE001
            logger.warning("yt-dlp external downloader not found: ffmpeg downloads are unbounded")
            return False
    base = getattr(external, "Popen", None)
    if not isinstance(base, type) or not issubclass(base, subprocess.Popen):
        logger.warning("yt-dlp external downloader changed: ffmpeg downloads are unbounded")
        return False
    if getattr(base, "_deadline_guard", False):
        return True

    class GuardedPopen(base):
        _deadline_guard = True
        _tripped = False

        def wait(self, timeout=None):
            if timeout is not None or self._tripped or getattr(_local, "d", None) is None:
                return super().wait(timeout)
            while True:
                try:
                    return super().wait(0.5)
                except subprocess.TimeoutExpired:
                    try:
                        check()
                    except DeadlineExceeded:
                        self._tripped = True
                        subprocess.Popen.kill(self)
                        super().wait()
                        raise

    external.Popen = GuardedPopen
    return True


def install_network_guards() -> dict[str, bool]:
    """Install every guard that still fits the libraries; log one line saying which are on."""
    state = {}
    for name, fn in (("socks", install_socks_guard), ("curl", install_curl_guard),
                     ("fragments", install_fragment_guard), ("ffmpeg", install_ffmpeg_guard)):
        try:
            state[name] = bool(fn())
        except Exception:  # noqa: BLE001 - never block startup: the firewall still applies
            logger.exception("installing the %s guard failed", name)
            state[name] = False
    shown = " ".join(f"{k}={'on' if v else 'off'}" for k, v in state.items())
    logger.info("network guards: %s", shown)
    return state


def install() -> None:
    """Idempotent: wrap the read paths of plain and TLS sockets."""
    for cls in (socket.socket, ssl.SSLSocket):
        for name in ("recv", "recv_into", "connect"):
            orig = cls.__dict__.get(name) or getattr(cls, name)
            if getattr(orig, "_deadline_guard", False):
                continue
            setattr(cls, name, _guarded(orig))


install()
