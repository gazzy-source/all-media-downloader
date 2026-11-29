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
#   ALLOW_LOCAL  host-local TCP endpoints the bot needs, space-separated
#                "ip:port" or "[ipv6]:port" (default: WARP SOCKS 127.0.0.1:40000,
#                PO-token provider 127.0.0.1:4416)
#
# A re-run builds the new rules in a separate chain and swaps it in, so the
# live chain is never empty or half-built. If building fails, the chain that
# was there stays in force; on a first install the bot user is rejected
# outright (fail closed) until the script succeeds.
set -Eeuo pipefail
BOT_USER=${BOT_USER:-mediabot}
ALLOW_LOCAL=${ALLOW_LOCAL:-127.0.0.1:40000 127.0.0.1:4416}
CHAIN=MEDIABOT_EGRESS
NEW=MEDIABOT_EGRESS_NEW
UID_BOT=$(id -u "$BOT_USER")

# Validate every input before touching any rule.
allow4=() allow6=()
for ep in $ALLOW_LOCAL; do
    if [[ "$ep" =~ ^([0-9]{1,3}(\.[0-9]{1,3}){3}):([0-9]{1,5})$ ]]; then
        allow4+=("${BASH_REMATCH[1]} ${BASH_REMATCH[3]}")
    elif [[ "$ep" =~ ^\[([0-9A-Fa-f:.]+)\]:([0-9]{1,5})$ ]]; then
        allow6+=("${BASH_REMATCH[1]} ${BASH_REMATCH[2]}")
    else
        echo "mediabot-egress: bad ALLOW_LOCAL entry '$ep' (want ip:port or [ipv6]:port)" >&2
        exit 2
    fi
done

owner=(-m owner --uid-owner "$UID_BOT")

build() {  # build <iptables|ip6tables>: fill $NEW for that family
    local ipt=$1
    $ipt -F "$NEW" 2>/dev/null || $ipt -N "$NEW"
    # Replies on connections already allowed (or accepted by the bot user).
    $ipt -A "$NEW" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
    if [ "$ipt" = iptables ]; then
        $ipt -A "$NEW" -d 127.0.0.53,127.0.0.54 -p udp --dport 53 -j RETURN
        $ipt -A "$NEW" -d 127.0.0.53,127.0.0.54 -p tcp --dport 53 -j RETURN
        for a in "${allow4[@]}"; do
            set -- $a
            $ipt -A "$NEW" -d "$1" -p tcp --dport "$2" -j RETURN
        done
        for net in 127.0.0.0/8 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 \
                   100.64.0.0/10 0.0.0.0/8 192.0.0.0/24 198.18.0.0/15 224.0.0.0/4 \
                   240.0.0.0/4 255.255.255.255/32; do
            $ipt -A "$NEW" -d "$net" -j REJECT
        done
    else
        for a in "${allow6[@]}"; do
            set -- $a
            $ipt -A "$NEW" -d "$1" -p tcp --dport "$2" -j RETURN
        done
        # Loopback, ULA (incl. a tailnet's fd7a::/48), link-local, multicast,
        # IPv4-mapped and both NAT64 prefixes of the IPv4 ranges above.
        for net in ::1/128 fc00::/7 fe80::/10 ff00::/8 ::ffff:0:0/96 64:ff9b::/96 \
                   64:ff9b:1::/48; do
            $ipt -A "$NEW" -d "$net" -j REJECT
        done
    fi
    # Any address of this host itself (e.g. its own interface IPs).
    $ipt -A "$NEW" -m addrtype --dst-type LOCAL -j REJECT
}

swap() {  # swap <iptables|ip6tables>: point OUTPUT at $NEW, then rename it to $CHAIN
    local ipt=$1
    $ipt -I OUTPUT 1 "${owner[@]}" -j "$NEW"
    while $ipt -C OUTPUT "${owner[@]}" -j "$CHAIN" 2>/dev/null; do
        $ipt -D OUTPUT "${owner[@]}" -j "$CHAIN"
    done
    if $ipt -L "$CHAIN" -n >/dev/null 2>&1; then
        $ipt -F "$CHAIN"
        $ipt -X "$CHAIN"
    fi
    $ipt -E "$NEW" "$CHAIN"
}

abort() {
    for ipt in iptables ip6tables; do
        # Drop the half-built chain; whatever was live before stays in force.
        while $ipt -C OUTPUT "${owner[@]}" -j "$NEW" 2>/dev/null; do
            $ipt -D OUTPUT "${owner[@]}" -j "$NEW" || break
        done
        $ipt -F "$NEW" 2>/dev/null && $ipt -X "$NEW" 2>/dev/null
        if ! $ipt -C OUTPUT "${owner[@]}" -j "$CHAIN" 2>/dev/null; then
            # First install: no previous chain to fall back on. Fail closed.
            $ipt -C OUTPUT "${owner[@]}" -j REJECT 2>/dev/null \
                || $ipt -I OUTPUT 1 "${owner[@]}" -j REJECT 2>/dev/null || true
        fi
    done
    echo "mediabot-egress: building the rules failed; previous rules kept" >&2
    exit 1
}
trap abort ERR

build iptables
build ip6tables
trap - ERR
swap iptables
swap ip6tables
# A fail-closed REJECT left by an earlier failed first install is not needed now.
for ipt in iptables ip6tables; do
    while $ipt -C OUTPUT "${owner[@]}" -j REJECT 2>/dev/null; do
        $ipt -D OUTPUT "${owner[@]}" -j REJECT
    done
done
