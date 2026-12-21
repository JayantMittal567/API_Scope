"""Small process-local rolling budget and concurrency coordinator for the advisor."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass
class _Entry:
    minute: float
    day: str
    tokens: int
    primary: bool
    requests: int = 1
    settled: bool = False
    folded: bool = False


@dataclass
class Reservation:
    code: str
    entry: _Entry | None = None
    reserved_tokens: int = 0
    settled: bool = False


class AdvisorBudget:
    """Atomic rolling request/token accounting; primary usage is never rejected."""

    def __init__(
        self,
        *,
        rpm: int = 10,
        rpd: int = 60,
        tpm: int = 24_000,
        tpd: int = 120_000,
        reserve_pct: int = 60,
        max_concurrent: int = 1,
        monotonic: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.rpm, self.rpd, self.tpm, self.tpd = rpm, rpd, tpm, tpd
        self.reserve_pct, self.max_concurrent = reserve_pct, max_concurrent
        self._mono, self._utcnow = monotonic, utcnow
        self._entries: deque[_Entry] = deque()
        self._day = ""
        self._day_requests = 0
        self._day_tokens = 0
        self._active = 0
        self._lock = threading.Lock()

    def _prune(self, now: float, day: str) -> None:
        if self._day != day:
            self._day = day
            self._day_requests = 0
            self._day_tokens = 0
        kept: deque[_Entry] = deque()
        for entry in self._entries:
            if now - entry.minute < 60:
                kept.append(entry)
                continue
            # Fold settled same-day entries out of the rolling deque so memory stays bounded.
            if not entry.folded:
                if entry.day == day:
                    self._day_requests += entry.requests
                    self._day_tokens += entry.tokens
                entry.folded = True
            if not entry.settled:
                # Retain active unsettled calls only until settlement adjusts daily totals.
                kept.append(entry)
        self._entries = kept

    def configure(self, **settings: int) -> None:
        with self._lock:
            for key in ("rpm", "rpd", "tpm", "tpd", "reserve_pct", "max_concurrent"):
                if key in settings:
                    setattr(self, key, settings[key])

    def reserve(self, tokens: int, *, primary: bool = False) -> Reservation:
        tokens = max(0, tokens)
        now = self._mono()
        day = self._utcnow().date().isoformat()
        with self._lock:
            self._prune(now, day)
            minute = [entry for entry in self._entries if now - entry.minute < 60]
            if primary:
                entry = _Entry(now, day, tokens, True)
                self._entries.append(entry)
                return Reservation("admitted", entry, tokens)
            if self._active >= self.max_concurrent:
                return Reservation("advisor_busy")
            minute_requests = sum(entry.requests for entry in minute)
            daily_requests = self._day_requests + sum(
                entry.requests
                for entry in self._entries
                if entry.day == day and not entry.folded
            )
            minute_tokens = sum(entry.tokens for entry in minute)
            daily_tokens = self._day_tokens + sum(
                entry.tokens
                for entry in self._entries
                if entry.day == day and not entry.folded
            )
            if (
                minute_requests >= self.rpm
                or daily_requests >= self.rpd
                or minute_tokens + tokens > self.tpm
                or daily_tokens + tokens > self.tpd
            ):
                return Reservation("app_budget_exhausted")
            reserve_requests = int(self.rpm * self.reserve_pct / 100)
            reserve_daily = int(self.rpd * self.reserve_pct / 100)
            reserve_minute_tokens = int(self.tpm * self.reserve_pct / 100)
            reserve_daily_tokens = int(self.tpd * self.reserve_pct / 100)
            if (
                minute_requests + 1 > self.rpm - reserve_requests
                or daily_requests + 1 > self.rpd - reserve_daily
                or minute_tokens + tokens > self.tpm - reserve_minute_tokens
                or daily_tokens + tokens > self.tpd - reserve_daily_tokens
            ):
                return Reservation("primary_capacity_reserved")
            self._active += 1
            entry = _Entry(now, day, tokens, False)
            self._entries.append(entry)
            return Reservation("admitted", entry, tokens)

    def settle(
        self,
        reservation: Reservation,
        actual_tokens: int | None = None,
        *,
        dispatched: bool = True,
    ) -> None:
        if reservation.entry is None:
            return
        with self._lock:
            entry = reservation.entry
            if reservation.settled:
                return
            reservation.settled = True
            entry.settled = True
            if not entry.primary:
                self._active = max(0, self._active - 1)
            if not dispatched:
                if entry.folded and self._day == entry.day:
                    self._day_requests = max(0, self._day_requests - entry.requests)
                    self._day_tokens = max(0, self._day_tokens - entry.tokens)
                entry.requests = 0
                entry.tokens = 0
                with suppress(ValueError):
                    self._entries.remove(entry)
            elif type(actual_tokens) is int and actual_tokens >= 0:
                delta = actual_tokens - entry.tokens
                entry.tokens = actual_tokens
                if entry.folded:
                    if self._day == entry.day:
                        self._day_tokens = max(0, self._day_tokens + delta)
                    with suppress(ValueError):
                        self._entries.remove(entry)
            elif entry.folded:
                with suppress(ValueError):
                    self._entries.remove(entry)


_shared_lock = threading.Lock()
_shared: AdvisorBudget | None = None


def shared_budget(**settings: int) -> AdvisorBudget:
    """Return the coordinator observed by all live Gemini provider instances."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = AdvisorBudget(**settings)
        elif settings:
            _shared.configure(**settings)
        return _shared
