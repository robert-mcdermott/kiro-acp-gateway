"""Tests for the minute-by-minute history behind the dashboard's charts."""

from __future__ import annotations

import asyncio
from pathlib import Path

from kiro_acp.gateway.backend import TurnOptions
from kiro_acp.gateway.conversation import Conversation
from kiro_acp.gateway.history import MINUTES, History, percentile
from tests.test_gateway import FakeKiroBackend, make_settings


class Clock:
    def __init__(self, now: float = 1_000_000 * 60) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def turn(history: History, model: str = "a", seconds: float = 1.0, **extra) -> None:
    history.turn(
        **{"model": model, "seconds": seconds, "credits": 0.5, "reused": True, "ok": True} | extra
    )


def test_percentile_is_nearest_rank() -> None:
    assert percentile([], 0.5) is None
    assert percentile([3, 1, 2], 0.5) == 2
    assert percentile(list(range(1, 101)), 0.95) == 95


def test_points_cover_the_window_and_totals_add_up() -> None:
    clock = Clock()
    history = History(clock)
    turn(history, "a", 2.0)
    clock.now += 120
    turn(history, "b", 8.0, reused=False)
    turn(history, "b", 1.0, ok=False)  # charged, but its failure is counted separately
    history.failure()
    history.retry()

    shown = history.snapshot(900)
    assert (shown["window"], shown["step"], len(shown["points"])) == (900, 60, 15)
    assert shown["points"][-1]["time"] == clock.now
    assert [p["completed"] for p in shown["points"][-3:]] == [1, 0, 1]
    assert shown["points"][-1]["failed"] == 1 and shown["points"][-2]["p50"] is None
    assert shown["totals"] == {
        "completed": 2,
        "failed": 1,
        "retried": 1,
        "reused": 1,
        "credits": 1.5,
        "p50": 2.0,
        "p95": 8.0,
    }
    assert [(m["model"], m["turns"], m["credits"]) for m in shown["models"]] == [
        ("a", 1, 0.5),
        ("b", 1, 1.0),
    ]


def test_a_model_keeps_its_slot_when_others_leave_the_window() -> None:
    clock = Clock()
    history = History(clock)
    turn(history, "a")
    clock.now += 3600
    turn(history, "b")
    assert [(m["model"], m["slot"]) for m in history.snapshot(900)["models"]] == [("b", 1)]


def test_a_long_turn_shows_as_load_in_every_minute_it_ran() -> None:
    clock = Clock()
    history = History(clock)
    history.load(3, 1)
    clock.now += 240
    history.load(0, 0)
    clock.now += 60
    points = history.snapshot(900)["points"]
    assert [(p["active"], p["waiting"]) for p in points[-7:]] == [(0, 0), *[(3, 1)] * 5, (0, 0)]


def test_wider_windows_group_minutes_and_old_ones_are_dropped() -> None:
    clock = Clock()
    history = History(clock)
    for _ in range(MINUTES + 100):
        turn(history)
        clock.now += 60
    assert len(history._minutes) <= MINUTES
    day = history.snapshot(86400)
    assert len(day["points"]) == 96 and day["points"][50]["completed"] == 15
    assert history.snapshot(5000)["window"] == 3600  # the nearest supported window


def test_a_clock_set_back_does_not_break_recording() -> None:
    clock = Clock()
    history = History(clock)
    turn(history)
    clock.now -= 7200
    turn(history)
    assert history.snapshot(900)["totals"]["completed"] == 2


async def test_backend_records_slots_in_use_and_waiting(tmp_path: Path) -> None:
    backend = FakeKiroBackend(make_settings(tmp_path, max_concurrency=1))
    release = asyncio.Event()

    async def attempts(*_args):
        await release.wait()
        yield None

    backend._attempts = attempts  # type: ignore[method-assign]

    async def run() -> None:
        async for _ in backend.run(Conversation(messages=[]), TurnOptions(model=None)):
            pass

    try:
        first = asyncio.create_task(run())
        await asyncio.sleep(0.05)
        point = backend.stats(900)["history"]["points"][-1]
        assert (point["active"], point["waiting"]) == (1, 0)
        second = asyncio.create_task(run())
        await asyncio.sleep(0.05)
        point = backend.stats(900)["history"]["points"][-1]
        assert (point["active"], point["waiting"]) == (1, 1)
        release.set()
        await asyncio.gather(first, second)
        assert backend.metrics._history._load == (0, 0)
    finally:
        await backend.stop()
