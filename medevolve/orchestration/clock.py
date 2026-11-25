"""Logical clock for experiment replays: the same stream and decisions give the same timestamps.

Modules 3–6 read the clock only for metadata (`validated_at`, audit `at`, review `created_at` /
`decided_at`, `committed_at`); no decision depends on it. A replay of an experiment should still
reproduce every stored record, so `run_experiment` pins time to the stream instead of the wall
clock: before cycle t the clock moves to the latest acquisition time of the records in X_t, and
every read advances it by one microsecond (strictly increasing, so ordering by time stays the
ordering of events). Timestamps from this clock are logical and say so in the run outputs; the
live pipeline keeps the wall clock.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

EPOCH = datetime(2000, 1, 1, tzinfo=UTC)


class LogicalClock:
    def __init__(self, start: datetime = EPOCH):
        if start.tzinfo is None:
            raise ValueError("LogicalClock needs a timezone-aware start")
        self._now = start
        self._ticks = 0

    def __call__(self) -> datetime:
        self._ticks += 1
        self._now += timedelta(microseconds=1)
        return self._now

    def advance_to(self, moment: str | datetime | None) -> None:
        """Move forward to `moment` (ISO-8601 or datetime); never moves back."""
        if moment is None:
            return
        at = datetime.fromisoformat(moment.replace("Z", "+00:00")) if isinstance(moment, str) else moment
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        if at > self._now:
            self._now = at

    @property
    def ticks(self) -> int:
        return self._ticks
