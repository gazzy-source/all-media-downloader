#!/usr/bin/env bash
# Owner-matched OUTPUT rules for the bot's service user. Safe to re-run.
#
# The bot's private-address guard (bot/utils/deadline.py) only sees Python
# sockets. libcurl (impersonated requests), ffmpeg and DNS rebinding go around
# it, so this chain is the backstop: the bot user may reach the local DNS stub,
# the WARP SOCKS proxy and the PO-token provider, and no other inward address.
#
# Installed as /usr/local/sbin/mediabot-egress and run at boot by
# deploy/systemd/mediabot-egress.service (before the bot starts).
#
#   BOT_USER     service user the rules apply to (default: mediabot)
#   ALLOW_LOCAL  host-local TCP endpoints the bot needs, "ip:port ..."
#                (default: WARP SOCKS 127.0.0.1:40000, PO-token provider 127.0.0.1:4416)
set -euo pipefail
BOT_USER=${BOT_USER:-mediabot}
ALLOW_LOCAL=${ALLOW_LOCAL:-127.0.0.1:40000 127.0.0.1:4416}
UID_BOT=$(id -u "$BOT_USER")
# Fail closed: if any rule below fails, the bot reaches nothing rather than
# running with a half-built chain.
trap 'iptables -I MEDIABOT_EGRESS 1 -j REJECT 2>/dev/null; ip6tables -I MEDIABOT_EGRESS 1 -j REJECT 2>/dev/null' ERR
for ipt in iptables ip6tables; do
    $ipt -N MEDIABOT_EGRESS 2>/dev/null || $ipt -F MEDIABOT_EGRESS
    $ipt -C OUTPUT -m owner --uid-owner "$UID_BOT" -j MEDIABOT_EGRESS 2>/dev/null \
        || $ipt -I OUTPUT 1 -m owner --uid-owner "$UID_BOT" -j MEDIABOT_EGRESS
done
# IPv4: allow exactly what the bot needs locally, refuse every other inward address
iptables -A MEDIABOT_EGRESS -d 127.0.0.53,127.0.0.54 -p udp --dport 53 -j RETURN
iptables -A MEDIABOT_EGRESS -d 127.0.0.53,127.0.0.54 -p tcp --dport 53 -j RETURN
for ep in $ALLOW_LOCAL; do
    iptables -A MEDIABOT_EGRESS -d "${ep%:*}" -p tcp --dport "${ep##*:}" -j RETURN
done
for net in 127.0.0.0/8 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 \
           100.64.0.0/10 0.0.0.0/8 224.0.0.0/4 255.255.255.255/32; do
    iptables -A MEDIABOT_EGRESS -d "$net" -j REJECT
done
# Any address of this host itself (e.g. its own interface IPs).
iptables -A MEDIABOT_EGRESS -m addrtype --dst-type LOCAL -j REJECT
# IPv6: loopback, ULA (incl. a tailnet's fd7a::/48), link-local,
# plus multicast, IPv4-mapped and NAT64 forms of the IPv4 ranges above.
for net in ::1/128 fc00::/7 fe80::/10 ff00::/8 ::ffff:0:0/96 64:ff9b::/96; do
    ip6tables -A MEDIABOT_EGRESS -d "$net" -j REJECT
done
ip6tables -A MEDIABOT_EGRESS -m addrtype --dst-type LOCAL -j REJECT
