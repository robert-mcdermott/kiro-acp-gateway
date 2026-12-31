"""The last day of gateway activity, minute by minute, for the dashboard's charts.

Prometheus is the place for long-term history; this keeps just enough in memory to show
when the gateway got busy, slow, or started failing without any other tool.
"""

from __future__ import annotations

import math
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from kiro_acp.gateway.conversation import JSON

MINUTES = 24 * 60
# window in seconds -> seconds per plotted point
WINDOWS = {900: 60, 3600: 60, 6 * 3600: 300, 24 * 3600: 900}
DEFAULT_WINDOW = 3600


@dataclass(slots=True)
class _Tally:
    """What happened in one minute, or in several added together."""

    completed: int = 0
    failed: int = 0
    retried: int = 0
    reused: int = 0
    active: int = 0  # most turn slots in use at one moment
    waiting: int = 0  # most requests waiting at one moment
    seconds: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    credits: dict[str, float] = field(default_factory=lambda: defaultdict(float))

    def add(self, other: _Tally) -> None:
        self.completed += other.completed
        self.failed += other.failed
        self.retried += other.retried
        self.reused += other.reused
        self.active = max(self.active, other.active)
        self.waiting = max(self.waiting, other.waiting)
        for model, values in other.seconds.items():
            self.seconds[model].extend(values)
        for model, value in other.credits.items():
            self.credits[model] += value

    def durations(self) -> list[float]:
        return [value for values in self.seconds.values() for value in values]


def percentile(values: list[float], share: float) -> float | None:
    """The nearest-rank percentile, or ``None`` without values."""
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[max(0, math.ceil(share * len(ordered)) - 1)], 2)


class History:
    """Per-minute tallies. Not locked: ``Metrics`` calls it while holding its own lock."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self.since = clock()
        self._minutes: dict[int, _Tally] = {}
        self._last = int(self.since // 60)
        self._load = (0, 0)
        # Order of first use, so a model keeps its chart colour whatever the window shows.
        self._models: list[str] = []

    def _now(self) -> _Tally:
        """This minute's tally, after giving skipped minutes the load that ran through them."""
        minute = max(self._last, int(self._clock() // 60))  # the clock may be set back
        if any(self._load):
            for skipped in range(max(self._last + 1, minute - MINUTES), minute + 1):
                tally = self._minutes.setdefault(skipped, _Tally())
                tally.active, tally.waiting = self._load
        if minute != self._last:
            self._last = minute
            for old in [m for m in self._minutes if m <= minute - MINUTES]:
                del self._minutes[old]
        return self._minutes.setdefault(minute, _Tally())

    def turn(self, *, model: str, seconds: float, credits: float, reused: bool, ok: bool) -> None:
        tally = self._now()
        if model not in self._models:
            self._models.append(model)
        # Kiro charges for failed turns too. The failure itself is counted by failure().
        tally.credits[model] += credits
        if ok:
            tally.completed += 1
            tally.reused += reused
            tally.seconds[model].append(seconds)

    def failure(self) -> None:
        self._now().failed += 1

    def retry(self) -> None:
        self._now().retried += 1

    def load(self, active: int, waiting: int) -> None:
        tally = self._now()
        self._load = (active, waiting)
        tally.active = max(tally.active, active)
        tally.waiting = max(tally.waiting, waiting)

    def snapshot(self, window: int = DEFAULT_WINDOW) -> JSON:
        """The window's points, oldest first, with totals and a breakdown by model."""
        if window not in WINDOWS:
            window = min(WINDOWS, key=lambda known: abs(known - window))
        step = WINDOWS[window]
        self._now()
        last = self._last * 60 // step
        points, total = [], _Tally()
        for index in range(last - window // step + 1, last + 1):
            tally = _Tally()
            for minute in range(index * step // 60, (index + 1) * step // 60):
                if minute in self._minutes:
                    tally.add(self._minutes[minute])
            total.add(tally)
            durations = tally.durations()
            points.append(
                {
                    "time": index * step,
                    "completed": tally.completed,
                    "failed": tally.failed,
                    "active": tally.active,
                    "waiting": tally.waiting,
                    "p50": percentile(durations, 0.5),
                    "p95": percentile(durations, 0.95),
                    "credits": {m: round(v, 5) for m, v in tally.credits.items() if v},
                }
            )
        durations = total.durations()
        return {
            "window": window,
            "windows": list(WINDOWS),
            "step": step,
            "since": self.since,
            "points": points,
            "totals": {
                "completed": total.completed,
                "failed": total.failed,
                "retried": total.retried,
                "reused": total.reused,
                "credits": round(sum(total.credits.values()), 5),
                "p50": percentile(durations, 0.5),
                "p95": percentile(durations, 0.95),
            },
            "models": [
                {
                    "model": model,
                    "slot": slot,
                    "turns": len(total.seconds.get(model, [])),
                    "credits": round(total.credits.get(model, 0.0), 5),
                    "p50": percentile(total.seconds.get(model, []), 0.5),
                    "p95": percentile(total.seconds.get(model, []), 0.95),
                }
                for slot, model in enumerate(self._models)
                if model in total.seconds or model in total.credits
            ],
        }
