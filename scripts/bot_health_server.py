#!/usr/bin/env python3
"""
Health endpoint for Uptime Kuma.

"down" (503) when users can't be served at all:
  - the systemd unit isn't active, or
  - the bot's heartbeat (data/heartbeat.json, written every 30s from its
    event loop) is older than 2 minutes — a hung loop or dead process, which
    "systemctl is-active" never noticed.
"degraded" (503) when it runs but something it depends on is broken:
  - polling stopped, the PO-token provider or the WARP proxy is unreachable,
  - the YouTube warm-up failed 2 times in a row, or the disk is nearly full.
"restart_pending" (503) when everything works but the bot runs an older commit
than the checkout on disk (pulled, never restarted): green means the deployed
code is the code serving users.

Results are cached for a few seconds: each check costs a subprocess and two
local connections, and this endpoint must stay cheap to poll.
"""
from __future__ import annotations

import json
import logging
import math
import os
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SERVICE = "all-media-downloader"
APP = Path(__file__).resolve().parent.parent
# Bind where Kuma can reach it and nothing else can; e.g. HEALTH_BIND=172.18.0.1
# (the docker bridge Kuma uses; deploy/harden_server.sh sets it in the unit).
# Loopback by default: a fresh install must not expose 9123 on every interface.
HOST = os.getenv("HEALTH_BIND", "127.0.0.1")
PORT = int(os.getenv("HEALTH_PORT", "9123"))
HEARTBEAT_MAX_AGE = 120
MIN_FREE_BYTES = 1 << 30  # 1 GB
CACHE_SECONDS = 5
logger = logging.getLogger(__name__)


def _env(name: str) -> str | None:
    """A setting from the environment, else from the bot's .env."""
    val = os.getenv(name)
    if val is None:
        try:
            for line in (APP / ".env").read_text(encoding="utf-8").splitlines():
                if line.strip().startswith(f"{name}="):
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
    return val or None


def pot_provider_up() -> bool:
    """No provider configured counts as fine (running without one is supported)."""
    import urllib.request

    url = _env("POT_PROVIDER_URL")
    if not url:
        return True
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/ping", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def proxy_up() -> bool:
    """The SOCKS/HTTP proxy port answers (WARP). No proxy configured = fine."""
    from urllib.parse import urlsplit

    proxy = _env("PROXY")
    if not proxy:
        return True
    try:
        p = urlsplit(proxy)
        host = p.hostname
        port = p.port
        if port is None:
            port = {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080}.get(
                p.scheme.lower()
            )
    except ValueError:
        return False
    if not host or not port:
        return False
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except OSError:
        return False


def _load_version():
    """bot/utils/version.py, loaded by path: this server must not import the bot."""
    import importlib.util

    try:
        spec = importlib.util.spec_from_file_location(
            "_bot_version", APP / "bot" / "utils" / "version.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.repo_commit
    except Exception:  # noqa: BLE001 - an unreadable checkout never pages anyone
        return lambda root: None


_repo_commit = _load_version()


def disk_commit() -> str | None:
    """The commit checked out on disk (what a restart would run)."""
    return _repo_commit(APP)


def service_active() -> bool:
    try:
        r = subprocess.run(["systemctl", "is-active", "--quiet", SERVICE],
                           check=False, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def heartbeat() -> dict:
    data_dir = Path(_env("DATA_DIR") or APP / "data")
    try:
        data = json.loads((data_dir / "heartbeat.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def check() -> tuple[int, dict]:
    active = service_active()
    hb = heartbeat()
    try:
        ts = float(hb.get("ts"))
        age = time.time() - ts
        if not math.isfinite(age) or age < 0:
            age = None
    except (TypeError, ValueError, OverflowError):
        age = None
    alive = active and age is not None and age < HEARTBEAT_MAX_AGE
    try:
        free = shutil.disk_usage(APP).free
    except OSError as e:
        logger.warning("health disk check failed (%s)", type(e).__name__)
        free = 0  # unknown disk headroom must not be reported as healthy
    try:
        warmup_fail_streak = int(hb.get("warmup_fail_streak") or 0)
        if warmup_fail_streak < 0:
            warmup_fail_streak = 2  # invalid data must not report healthy
    except (TypeError, ValueError, OverflowError):
        warmup_fail_streak = 2
    running = hb.get("commit") if isinstance(hb.get("commit"), str) else None
    on_disk = disk_commit()
    # Pulled but not restarted: the bot still serves the old code. Unknown on
    # either side (an older bot, an unreadable checkout) is never flagged.
    restart_pending = bool(running and on_disk and running != on_disk)
    checks = {
        "active": active,
        "commit": running[:7] if running else None,
        "on_disk": on_disk[:7] if on_disk else None,
        "restart_pending": restart_pending,
        "heartbeat_age_s": round(age) if age is not None else None,
        "polling": bool(hb.get("polling")),
        "pot_provider": pot_provider_up(),
        "proxy": proxy_up(),
        "youtube_warmup_fail_streak": warmup_fail_streak,
        "disk_free_gb": round(free / (1 << 30), 1),
        "queue": {"running": hb.get("queue_running"), "waiting": hb.get("queue_waiting")},
    }
    degraded = not (checks["polling"] and checks["pot_provider"] and checks["proxy"]
                    and checks["youtube_warmup_fail_streak"] < 2
                    and free >= MIN_FREE_BYTES)
    status = ("down" if not alive else "degraded" if degraded
              else "restart_pending" if restart_pending else "ok")
    return (200 if status == "ok" else 503), {"status": status, "service": SERVICE, **checks}


_cache: dict = {"t": 0.0, "v": None}
_cache_lock = threading.Lock()


def cached_check() -> tuple[int, dict]:
    with _cache_lock:
        if _cache["v"] is None or time.monotonic() - _cache["t"] > CACHE_SECONDS:
            _cache["v"] = check()
            _cache["t"] = time.monotonic()
        return _cache["v"]


class Handler(BaseHTTPRequestHandler):
    timeout = 10  # a client that never finishes its request can't hold a thread

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] not in ("/", "/health", "/healthz"):
            self.send_response(404)
            self.end_headers()
            return
        code, payload = cached_check()
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:  # quiet
        return


if __name__ == "__main__":
    ThreadingHTTPServer.daemon_threads = True
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    httpd.serve_forever()
