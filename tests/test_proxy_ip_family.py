"""
Through the WARP proxy the exit IP family follows the destination we hand it:
an IPv4 literal leaves over WARP's IPv4 exit, an IPv6 literal over its IPv6
exit. Measured 2026-11-29: YouTube walled WARP's IPv4 exit for every
cookieless client (bot path 0/3) while its IPv6 exit passed (4/4, 2.6-4.6 s).
The VPS has no IPv6 of its own, so the OS orders IPv4 first; the SOCKS guard
must still pin a checked literal (no proxy-side re-resolution) but prefer the
IPv6 one unless PROXY_IP_FAMILY says otherwise.
"""
from __future__ import annotations

import socket

import pytest

import bot.utils.deadline as g

V4 = "142.250.183.14"
V6 = "2404:6800:4009:82a::200e"


def _gai(unspec, v6_only=None):
    def fake(host, port, family=0, type=0, *a, **k):
        if family == socket.AF_INET6:
            rows = v6_only if v6_only is not None else [x for x in unspec if ":" in x]
            if not rows:
                raise socket.gaierror("no AAAA")
            return [(socket.AF_INET6, 1, 6, "", (x, port, 0, 0)) for x in rows]
        return [((socket.AF_INET6 if ":" in x else socket.AF_INET), 1, 6, "",
                 ((x, port, 0, 0) if ":" in x else (x, port))) for x in unspec]
    return fake


@pytest.fixture
def guarded():
    with g.public_only({("127.0.0.1", 40000)}):
        yield


def test_prefers_ipv6_when_the_host_has_one(monkeypatch, guarded):
    monkeypatch.setattr(socket, "getaddrinfo", _gai([V4, V6]))
    monkeypatch.setattr(g, "_PROXY_FAMILY", "auto")
    assert g.check_destination(("www.youtube.com", 443)) == (V6, 443)


def test_asks_for_aaaa_when_the_os_hides_it(monkeypatch, guarded):
    # No IPv6 on the box: the unspecified lookup can come back IPv4-only.
    monkeypatch.setattr(socket, "getaddrinfo", _gai([V4], v6_only=[V6]))
    monkeypatch.setattr(g, "_PROXY_FAMILY", "auto")
    assert g.check_destination(("www.youtube.com", 443)) == (V6, 443)


def test_ipv4_only_host_still_works(monkeypatch, guarded):
    monkeypatch.setattr(socket, "getaddrinfo", _gai([V4], v6_only=[]))
    monkeypatch.setattr(g, "_PROXY_FAMILY", "auto")
    assert g.check_destination(("example.com", 443)) == (V4, 443)


def test_family_4_forces_ipv4(monkeypatch, guarded):
    monkeypatch.setattr(socket, "getaddrinfo", _gai([V4, V6]))
    monkeypatch.setattr(g, "_PROXY_FAMILY", "4")
    assert g.check_destination(("www.youtube.com", 443)) == (V4, 443)


def test_a_private_aaaa_is_refused(monkeypatch, guarded):
    monkeypatch.setattr(socket, "getaddrinfo", _gai([V4], v6_only=["fd00::1"]))
    monkeypatch.setattr(g, "_PROXY_FAMILY", "auto")
    with pytest.raises(g.PrivateAddressRefused):
        g.check_destination(("rebind.example", 443))


def test_ip_literals_pass_through(monkeypatch, guarded):
    monkeypatch.setattr(g, "_PROXY_FAMILY", "auto")
    assert g.check_destination((V4, 443)) == (V4, 443)


def test_family_setting_is_parsed(monkeypatch):
    assert g._parse_family("6") == "6"
    assert g._parse_family(" IPv4 ") == "4"
    assert g._parse_family("") == "auto"
    assert g._parse_family("nonsense") == "auto"


# ------------------------------------------------- automatic IPv6 -> IPv4 fallback
# Only the first checked literal is handed to the proxy. If WARP's IPv6 exit
# stops working, every dual-stack connection would fail until someone set
# PROXY_IP_FAMILY=4 and restarted. A failed SOCKS connect to an IPv6 literal
# now benches IPv6 process-wide for a while; the existing retries reconnect
# over IPv4.
from collections import namedtuple  # noqa: E402

from yt_dlp import socks as ysocks  # noqa: E402

_Proxy = namedtuple("_Proxy", "type host port username password remote_dns")


def _fake_socks(outcome):
    """A sockssocket stand-in whose connect fails per `outcome(address)`."""
    class FakeSocket:
        def __init__(self, ptype=ysocks.ProxyType.SOCKS5):
            self._proxy = _Proxy(ptype, "127.0.0.1", 40000, None, None, True)
            self.sent = []

        def connect(self, address):
            self.sent.append(address)
            err = outcome(address)
            if err is not None:
                raise err

        def connect_ex(self, address):
            # Like yt-dlp: the proxy connect's errno comes back as a number, a
            # failure after the handshake is raised.
            self.sent.append(address)
            err = outcome(address)
            if isinstance(err, ysocks.ProxyError):
                raise err
            return 0 if err is None else 111

    mod = type("socks", (), {"sockssocket": FakeSocket})
    assert g.install_socks_guard(mod) is True
    return FakeSocket


@pytest.fixture
def fresh_v6(monkeypatch):
    g._reset_v6_for_tests()
    monkeypatch.setattr(g, "_PROXY_FAMILY", "auto")
    monkeypatch.setattr(socket, "getaddrinfo", _gai([V4, V6]))
    yield
    g._reset_v6_for_tests()


def _v6_fails(address):
    return ysocks.Socks5Error(4) if ":" in address[0] else None


def test_a_failed_ipv6_connect_falls_back_to_ipv4(fresh_v6, guarded, caplog):
    Sock = _fake_socks(_v6_fails)
    s = Sock()
    with caplog.at_level("WARNING", logger=g.logger.name):
        with pytest.raises(ysocks.Socks5Error):
            s.connect(("www.youtube.com", 443))
        assert s.sent[-1] == (V6, 443)
        s.connect(("www.youtube.com", 443))  # the caller's retry
        assert s.sent[-1] == (V4, 443)
        Sock().connect(("www.youtube.com", 443))  # other sockets too
    assert sum("IPv6" in r.getMessage() for r in caplog.records) == 1


def test_ipv6_comes_back_after_the_bench(fresh_v6, guarded, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(g.time, "monotonic", lambda: clock[0])
    Sock = _fake_socks(_v6_fails)
    with pytest.raises(ysocks.Socks5Error):
        Sock().connect(("www.youtube.com", 443))
    assert g.check_destination(("www.youtube.com", 443)) == (V4, 443)
    clock[0] += g.V6_BENCH_SECONDS + 1
    assert g.check_destination(("www.youtube.com", 443)) == (V6, 443)


def test_connect_ex_failure_after_the_handshake_also_falls_back(fresh_v6, guarded):
    Sock = _fake_socks(lambda a: ysocks.Socks5Error(3) if ":" in a[0] else None)
    s = Sock()
    with pytest.raises(ysocks.Socks5Error):
        s.connect_ex(("www.youtube.com", 443))
    assert s.connect_ex(("www.youtube.com", 443)) == 0 and s.sent[-1] == (V4, 443)


@pytest.mark.parametrize("code", [1, 3, 4, 8])  # general, net/host unreachable, no AAAA type
def test_the_proxy_reporting_ipv6_unreachable_benches_it(fresh_v6, guarded, code):
    Sock = _fake_socks(lambda a: ysocks.Socks5Error(code) if ":" in a[0] else None)
    with pytest.raises(ysocks.Socks5Error):
        Sock().connect(("www.youtube.com", 443))
    assert g.check_destination(("www.youtube.com", 443)) == (V4, 443)


@pytest.mark.parametrize("err", [
    ConnectionRefusedError(111, "Connection refused"),  # nothing on 127.0.0.1:40000
    TimeoutError("timed out"),                          # the proxy itself is hung
    ysocks.Socks5Error(5),                              # this destination refused
    ysocks.Socks5Error(0xFF),                           # auth rejected: about the proxy
])
def test_failures_reaching_the_proxy_itself_do_not_bench_ipv6(fresh_v6, guarded, err):
    Sock = _fake_socks(lambda a: err)
    with pytest.raises(type(err)):
        Sock().connect(("www.youtube.com", 443))
    assert g.check_destination(("www.youtube.com", 443)) == (V6, 443)


def test_a_proxy_connect_failure_via_connect_ex_does_not_bench_ipv6(fresh_v6, guarded):
    Sock = _fake_socks(lambda a: ConnectionRefusedError())
    assert Sock().connect_ex(("www.youtube.com", 443)) != 0
    assert g.check_destination(("www.youtube.com", 443)) == (V6, 443)


def test_an_ipv4_failure_does_not_bench_ipv6(fresh_v6, guarded):
    Sock = _fake_socks(lambda a: ConnectionRefusedError() if ":" not in a[0] else None)
    monkeypatch_family = g._PROXY_FAMILY
    g._PROXY_FAMILY = "4"
    try:
        with pytest.raises(ConnectionRefusedError):
            Sock().connect(("www.youtube.com", 443))
    finally:
        g._PROXY_FAMILY = monkeypatch_family
    assert g.check_destination(("www.youtube.com", 443)) == (V6, 443)


def test_our_own_deadline_does_not_bench_ipv6(fresh_v6, guarded):
    Sock = _fake_socks(lambda a: g.DeadlineExceeded("timed out (job took too long)"))
    with pytest.raises(g.DeadlineExceeded):
        Sock().connect(("www.youtube.com", 443))
    assert g.check_destination(("www.youtube.com", 443)) == (V6, 443)


@pytest.mark.parametrize("ptype", [ysocks.ProxyType.SOCKS4, ysocks.ProxyType.SOCKS4A])
def test_a_socks4_proxy_always_gets_ipv4(fresh_v6, guarded, ptype):
    # SOCKS4 has no IPv6 address type: yt-dlp cannot even encode one.
    Sock = _fake_socks(lambda a: None)
    s = Sock(ptype)
    s.connect(("www.youtube.com", 443))
    assert s.sent[-1] == (V4, 443)
