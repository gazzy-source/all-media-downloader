#!/usr/bin/env bash
# Weekly yt-dlp update with an automatic rollback.
#
# Sites change their pages constantly and yt-dlp ships fixes every few days;
# a months-old yt-dlp is the most common reason a platform "stops working".
# This updates yt-dlp only (NOT the bgutil plugin, whose version must match
# the pinned provider image), runs the test suite, and restarts the bot. If
# the tests fail, the previous version is put back and the bot is untouched.
#
# Installed by the server setup as a systemd timer; safe to run by hand:
#   sudo /opt/all-media-downloader/scripts/update_ytdlp.sh
set -euo pipefail

APP=${APP:-/opt/all-media-downloader}
SVC=${SVC:-all-media-downloader}
OWNER=${OWNER:-ubuntu}          # owns the venv and the git checkout
PY="$APP/.venv/bin/python"

as_owner() { runuser -u "$OWNER" -- "$@"; }
version() { as_owner "$PY" -m pip show yt-dlp 2>/dev/null | awk '/^Version:/{print $2}'; }

before=$(version)
as_owner "$PY" -m pip install --quiet --upgrade yt-dlp
after=$(version)

if [ "$before" = "$after" ]; then
    logger -t ytdlp-update "yt-dlp $before is already the latest"
    exit 0
fi

# The full suite needs requirements-dev.txt; a minimal install gets an import
# smoke test instead of a false "tests failed" rollback every week.
#
# Canary tests (-m canary) fail when yt-dlp changes the code a site fix in
# bot/utils/site_fixes.py works around - usually because yt-dlp fixed the site
# itself. That is news for the operator (drop the fix), never a reason to roll
# back: rejecting exactly the release that fixes a site would freeze yt-dlp.
# They run separately below and only log a warning.
canaries=""
if as_owner "$PY" -c "import pytest, pytest_asyncio" 2>/dev/null; then
    check="'$PY' -m pytest -q -p no:cacheprovider -m 'not canary' tests/"
    canaries="'$PY' -m pytest -q -p no:cacheprovider -m canary tests/"
else
    logger -t ytdlp-update "pytest not installed - running an import smoke test only"
    check="'$PY' -c 'import yt_dlp, bot.main, bot.services.downloader'"
fi

# Restart only when nobody is downloading (up to 30 min), so the weekly
# update never cuts a user's transfer. The bot's heartbeat says how busy it is.
wait_idle() {
    for _ in $(seq 1 60); do
        # The system python, not the venv one: this script runs as root, and
        # the venv is writable by its owner.
        busy=$(/usr/bin/python3 - "$APP/data/heartbeat.json" <<'EOF' 2>/dev/null || echo 0
import json, sys, time
d = json.load(open(sys.argv[1]))
fresh = time.time() - d.get("ts", 0) < 120
# "busy" also counts uploads, inline jobs and links being read (older
# bots wrote only the queue fields).
print(d.get("busy", d.get("queue_running", 0) + d.get("queue_waiting", 0)) if fresh else 0)
EOF
)
        [ "${busy:-0}" = "0" ] && return 0
        sleep 30
    done
    logger -t ytdlp-update "bot still busy after 30 min - restarting anyway"
}

if as_owner bash -c "cd '$APP' && $check >/tmp/ytdlp-update-tests.log 2>&1"; then
    if [ -n "$canaries" ] && \
        ! as_owner bash -c "cd '$APP' && $canaries >/tmp/ytdlp-update-canaries.log 2>&1"; then
        logger -p user.warning -t ytdlp-update \
            "yt-dlp $after changed code a site fix works around: review bot/utils/site_fixes.py (see /tmp/ytdlp-update-canaries.log); update kept"
    fi
    wait_idle
    systemctl restart "$SVC"
    logger -t ytdlp-update "yt-dlp updated $before -> $after; tests passed; $SVC restarted"
else
    as_owner "$PY" -m pip install --quiet "yt-dlp==$before"
    logger -p user.err -t ytdlp-update \
        "yt-dlp $after FAILED the test suite; rolled back to $before (see /tmp/ytdlp-update-tests.log)"
    exit 1
fi
