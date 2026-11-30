"""
What the health check reads. The old check asked systemd "is the unit
active?" and pinged the PO-token provider — so a hung event loop, dead
polling, a failing YouTube pipeline or a full disk all reported "ok".

The bot writes data/heartbeat.json every 30s from its own event loop: a stale
file means the loop (or the whole bot) is stuck. It also says whether polling
runs, how the last YouTube warm-up went, and which commit this process is
running (read once at start), so the health check can tell a `git pull` that
was never followed by a restart.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

from bot.config import BASE_DIR, DATA_DIR
from bot.utils.version import repo_commit

logger = logging.getLogger(__name__)

PATH = DATA_DIR / "heartbeat.json"
# The code this process loaded: what is on disk can move on with a git pull.
RUNNING_COMMIT: str | None = repo_commit(BASE_DIR)

state: dict[str, Any] = {
    "warmup_ok_at": None,     # last time the YouTube pipeline extracted fine
    "warmup_fail_streak": 0,  # consecutive failed warm-ups
    "warmup_error": None,
}


def warmup_result(ok: bool, error: str | None = None) -> None:
    if ok:
        state.update(warmup_ok_at=time.time(), warmup_fail_streak=0, warmup_error=None)
    else:
        state["warmup_fail_streak"] += 1
        state["warmup_error"] = (error or "")[:200]


def write(polling: bool, running: int, waiting: int, busy: int | None = None) -> None:
    data = {
        "ts": time.time(),
        "pid": os.getpid(),
        "polling": polling,
        "commit": RUNNING_COMMIT,
        "queue_running": running,
        "queue_waiting": waiting,
        # Anything a restart would cut (downloads, uploads, inline jobs, links
        # being read). The restart scripts wait for this to be 0.
        "busy": running + waiting if busy is None else busy,
        **state,
    }
    tmp = PATH.with_suffix(".tmp")
    try:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, PATH)
    except OSError as e:
        logger.warning("could not write the heartbeat: %s", e)
