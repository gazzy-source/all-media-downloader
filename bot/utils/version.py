"""
Which commit a checkout is on, read straight from `.git` (no `git` binary).

Standard library only: the health server runs on the system Python and loads
this file directly, so it must not import anything from the bot.
"""

from __future__ import annotations

import re
from pathlib import Path

_SHA = re.compile(r"[0-9a-f]{40}")


def repo_commit(root: Path) -> str | None:
    """The HEAD commit of the checkout at `root`, or None if it can't be read."""
    git = Path(root) / ".git"
    try:
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref = head[5:].strip()
            loose = git / ref
            if loose.is_file():
                sha = loose.read_text(encoding="utf-8").strip()
            else:
                sha = next((line.split()[0] for line in
                            (git / "packed-refs").read_text(encoding="utf-8").splitlines()
                            if line.endswith(" " + ref)), "")
        else:
            sha = head
    except (OSError, ValueError):
        return None
    return sha if _SHA.fullmatch(sha) else None
