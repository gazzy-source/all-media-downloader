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
"""

from __future__ import annotations

import socket
import ssl
import threading
import time
from contextlib import contextmanager
from typing import Iterator

_local = threading.local()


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

    Python sockets only: curl (impersonation) and ffmpeg are covered by the
    host egress firewall (deploy/mediabot-egress.sh).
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


def install() -> None:
    """Idempotent: wrap the read paths of plain and TLS sockets."""
    for cls in (socket.socket, ssl.SSLSocket):
        for name in ("recv", "recv_into", "connect"):
            orig = cls.__dict__.get(name) or getattr(cls, name)
            if getattr(orig, "_deadline_guard", False):
                continue
            setattr(cls, name, _guarded(orig))


install()
