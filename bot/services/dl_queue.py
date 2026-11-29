"""
One fair download queue for every entry point (DM, groups/channels, inline).

The downloader's own semaphore made waiting jobs wait silently and in no
particular order. This queue hands out the same number of slots first-come
first-served (buyers ahead of free, for up to a minute), and tells each waiting job its place in
line whenever it changes, so users see "#3 in line" instead of a frozen bar.

Fair between people too: one user runs at most PER_USER jobs at a time (a
5-link group message, or a premium user pasting links, used to take every
slot); their next job waits while other users' jobs behind it go first.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections import Counter
from typing import Any, Awaitable, Callable

from bot.config import (
    ADMIN_IDS,
    MAX_CONCURRENT_DOWNLOADS,
    QUEUE_MAX_WAITING,
    QUEUE_MAX_WAITING_PER_USER,
)

logger = logging.getLogger(__name__)

PositionCallback = Callable[[int], Awaitable[Any]]
PER_USER = 2
# A free job that has waited this long ranks with the paid ones, so paid
# accounts (priority, 5x hourly limit) can't keep every slot forever.
PRIORITY_AGING_S = 60.0


QUEUE_FULL_TEXT = "The bot is very busy right now. Please try again in a minute."
OWNER_QUEUE_FULL_TEXT = ("You already have several downloads waiting. "
                         "Send more when they're done.")


class QueueFull(RuntimeError):
    """
    Too many jobs already waiting. Every waiting job holds one of the
    bot's concurrent-update slots; a burst that filled them delayed
    everything else, including payment confirmations Telegram wants
    answered within 10 s.
    """

    def __init__(self, text: str = QUEUE_FULL_TEXT) -> None:
        super().__init__(text)


class DownloadQueue:
    def __init__(self, slots: int, per_user: int = PER_USER,
                 max_waiting: int = QUEUE_MAX_WAITING,
                 max_waiting_per_owner: int = QUEUE_MAX_WAITING_PER_USER) -> None:
        self.slots = max(1, slots)
        self.max_waiting = max(1, max_waiting)
        # One owner's share of the waiting list: without it a single account
        # filled all of it, and every other user got QueueFull.
        self.max_waiting_per_owner = max(1, max_waiting_per_owner)
        self.per_user = max(1, per_user)
        self.running = 0
        self._running_by: Counter = Counter()
        # (priority rank, ticket, owner, enqueued at), in arrival order
        self._waiting: list[tuple[int, int, Any, float]] = []
        self._tickets = itertools.count()
        self._changed = asyncio.Event()
        self._notes: set[asyncio.Task] = set()

    @property
    def waiting(self) -> int:
        return len(self._waiting)

    def _ordered(self) -> list:
        """Paid first, then by arrival; a free job ages into the paid rank."""
        now = time.monotonic()
        return sorted(self._waiting, key=lambda e: (
            0 if e[0] == 0 or now - e[3] >= PRIORITY_AGING_S else 1, e[1]))

    def _position(self, entry) -> int:
        return self._ordered().index(entry) + 1

    def _next(self):
        """The first waiting entry whose owner isn't already at their cap."""
        if self.running >= self.slots:
            return None
        for e in self._ordered():
            if e[2] is None or self._running_by[e[2]] < self.per_user:
                return e
        return None

    def _wake(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def _tell(self, on_position: PositionCallback, pos: int) -> None:
        # Fired, not awaited: a slow Telegram edit must never hold this job
        # (or the free slot it is about to take) in line.
        async def note():
            try:
                await on_position(pos)
            except Exception:  # a status edit failing must not lose the job
                logger.debug("queue position update failed", exc_info=True)

        task = asyncio.ensure_future(note())
        self._notes.add(task)
        task.add_done_callback(self._notes.discard)

    async def run(
        self,
        job: Callable[[], Awaitable[Any]],
        *,
        on_position: PositionCallback | None = None,
        priority: bool = False,
        owner: Any = None,
    ) -> Any:
        if len(self._waiting) >= self.max_waiting:
            raise QueueFull
        if owner is not None and owner not in ADMIN_IDS and sum(
                1 for e in self._waiting if e[2] == owner) >= self.max_waiting_per_owner:
            raise QueueFull(OWNER_QUEUE_FULL_TEXT)
        entry = (0 if priority else 1, next(self._tickets), owner, time.monotonic())
        self._waiting.append(entry)
        self._wake()  # positions behind a priority job just moved
        told = None
        try:
            while self._next() != entry:
                pos = self._position(entry)
                if on_position is not None and pos != told:
                    told = pos
                    self._tell(on_position, pos)
                changed = self._changed
                try:
                    await asyncio.wait_for(changed.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
        except BaseException:
            if entry in self._waiting:
                self._waiting.remove(entry)
                self._wake()
            raise
        self._waiting.remove(entry)
        self.running += 1
        if owner is not None:
            self._running_by[owner] += 1
        self._wake()
        try:
            return await job()
        finally:
            self.running -= 1
            if owner is not None:
                self._running_by[owner] -= 1
                if self._running_by[owner] <= 0:
                    del self._running_by[owner]
            self._wake()


download_queue = DownloadQueue(MAX_CONCURRENT_DOWNLOADS)
