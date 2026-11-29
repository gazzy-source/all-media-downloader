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
