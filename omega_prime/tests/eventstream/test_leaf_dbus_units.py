"""Leaf D-Bus unit-state source tests: mapping table, resync, degraded mode."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from omega_prime.eventstream.envelope import PublishRequest
from omega_prime.eventstream.leaf.dbus_units import (
    TRANSITION_TABLE,
    BusConnectionError,
    BusPermissionError,
    DbusUnitsSource,
    UnitNotLoadedError,
    UnitSnapshot,
    UnitUpdate,
    classify_transition,
    map_transition,
    units_from_env,
)

_DBUS_SOURCE = (
    Path(__file__).resolve().parents[2] / "eventstream" / "leaf" / "dbus_units.py"
)

UNIT = "probe.service"


def _snap(
    state: str,
    *,
    unit: str = UNIT,
    unit_type: str | None = "simple",
    result: str | None = None,
    invocation: str = "inv-1",
) -> UnitSnapshot:
    return UnitSnapshot(
        unit=unit,
        active_state=state,
        invocation_id=invocation,
        unit_type=unit_type,
        result=result,
    )


class FakeBus:
    """Scripted UnitBus: snapshots set by the test, updates fed by queue."""

    def __init__(
        self,
        snapshots: dict[str, UnitSnapshot] | None = None,
        *,
        subscribe_error: Exception | None = None,
    ) -> None:
        self.snapshots = dict(snapshots or {})
        self._subscribe_error = subscribe_error
        self._queue: asyncio.Queue[UnitUpdate | None] = asyncio.Queue()
        self.subscribed: list[str] = []
        self.closed = False

    async def subscribe(self, units: Sequence[str]) -> None:
        if self._subscribe_error is not None:
            raise self._subscribe_error
        self.subscribed = list(units)

    async def snapshot(self, unit: str) -> UnitSnapshot:
        try:
            return self.snapshots[unit]
        except KeyError:
            raise UnitNotLoadedError(unit) from None

    async def updates(self) -> AsyncIterator[UnitUpdate]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    def feed(self, update: UnitUpdate) -> None:
        self._queue.put_nowait(update)

    def disconnect(self) -> None:
        self._queue.put_nowait(None)

    async def close(self) -> None:
        self.closed = True


def _signal(*names: str, unit: str = UNIT) -> UnitUpdate:
    return UnitUpdate(unit=unit, changed=frozenset(names))


def _state_signal(state: str, *, unit: str = UNIT, **extra: Any) -> UnitUpdate:
    """A PropertiesChanged carrying the new ActiveState (the live shape)."""
    values: dict[str, Any] = {"ActiveState": state, **extra}
    return UnitUpdate(unit=unit, changed=frozenset(values), values=values)


async def _wait_for(predicate: Any, *, timeout: float = 10.0) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=timeout)


# -- the mapping table, row by row -------------------------------------------


def test_transition_table_rows() -> None:
    cases: list[tuple[UnitSnapshot, UnitSnapshot, str, list[str]]] = [
        (
            _snap("inactive"),
            _snap("activating"),
            "activating-started",
            ["omega.job.started"],
        ),
        (
            _snap("activating"),
            _snap("active", unit_type="oneshot"),
            "oneshot-succeeded",
            ["omega.job.succeeded"],
        ),
        (
            _snap("inactive"),
            _snap("active", unit_type="oneshot"),
            "oneshot-succeeded",
            ["omega.job.succeeded"],
        ),
        (
            _snap("inactive"),
            _snap("active", unit_type="simple"),
            "entered-active-started",
            ["omega.job.started"],
        ),
        (
            _snap("failed", result="exit-code"),
            _snap("active", unit_type="simple"),
            "entered-active-started",
            ["omega.job.started"],
        ),
        (
            _snap("activating"),
            _snap("failed", result="exit-code"),
            "entered-failed",
            ["omega.job.failed"],
        ),
        (
            _snap("active"),
            _snap("failed", result="watchdog"),
            "entered-failed",
            ["omega.job.failed"],
        ),
        (
            _snap("deactivating"),
            _snap("inactive"),
            "stopped-cancelled",
            ["omega.job.cancelled"],
        ),
        (
            _snap("active"),
            _snap("inactive", result="success"),
            "clean-exit-succeeded",
            ["omega.job.succeeded"],
        ),
        (
            _snap("activating"),
            _snap("inactive", result="success"),
            "clean-exit-succeeded",
            ["omega.job.succeeded"],
        ),
        (
            _snap("active"),
            _snap("inactive", result="exit-code"),
            "error-exit-failed",
            ["omega.job.failed"],
        ),
        # Observed rows: counted, never guessed into events.
        (_snap("activating"), _snap("active", unit_type="simple"), "observed", []),
        (_snap("active"), _snap("deactivating"), "observed", []),
        (_snap("active"), _snap("reloading"), "observed", []),
        (_snap("failed", result="exit-code"), _snap("inactive"), "observed", []),
        (_snap("active"), _snap("active"), "observed", []),
        (_snap("inactive"), _snap("inactive"), "observed", []),
    ]
    seen_rows = set()
    for prev, cur, row_name, expected_types in cases:
        assert classify_transition(prev, cur) == row_name, (prev, cur)
        name, events = map_transition(prev, cur, job_id="job-x")
        assert name == row_name
        assert [event_type for event_type, _ in events] == expected_types
        seen_rows.add(row_name)
    assert seen_rows == {row.name for row in TRANSITION_TABLE}


def test_transition_payloads_carry_classes_not_content() -> None:
    _, events = map_transition(
        _snap("active"), _snap("failed", result="exit-code"), job_id="job-9"
    )
    [(event_type, data)] = events
    assert event_type == "omega.job.failed"
    assert data == {
        "job_id": "job-9",
        "actor": "omega-eventstream-leaf",
        "state": "failed",
        "reason": "systemd-result:exit-code",
    }
    # An unparseable Result value degrades to the unknown class, never raw.
    _, events = map_transition(
        _snap("active"), _snap("failed", result="Weird Value!!"), job_id="job-9"
    )
    assert events[0][1]["reason"] == "systemd-result:unknown"
    _, events = map_transition(_snap("deactivating"), _snap("inactive"), job_id="job-9")
    assert events[0][1]["reason"] == "unit-stopped"


# -- the source over a fake bus -----------------------------------------------


def test_full_lifecycle_over_signals() -> None:
    async def scenario() -> list[PublishRequest]:
        bus = FakeBus(snapshots={UNIT: _snap("inactive")})
        source = DbusUnitsSource([UNIT], bus_factory=lambda: bus)
        appended: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(appended.append, stop))
        await _wait_for(lambda: source.stats.baselines == 1)
        assert appended == []  # baseline only: nothing for the initial state
        bus.feed(_state_signal("activating", InvocationID="inv-1"))
        await _wait_for(lambda: len(appended) == 1)
        bus.feed(_state_signal("failed", Result="exit-code"))
        await _wait_for(lambda: len(appended) == 2)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        return appended

    appended = asyncio.run(scenario())
    assert [request.event.type for request in appended] == [
        "omega.job.started",
        "omega.job.failed",
    ]
    # Started and terminal share one job id, and the key is that id.
    assert {request.key for request in appended} == {f"{UNIT}:inv-1"}
    assert appended[0].event.data["worker"] == "systemd"
    assert appended[1].event.data["reason"] == "systemd-result:exit-code"


def test_signal_without_active_state_is_ignored() -> None:
    async def scenario() -> DbusUnitsSource:
        bus = FakeBus(snapshots={UNIT: _snap("active")})
        source = DbusUnitsSource([UNIT], bus_factory=lambda: bus)
        appended: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(appended.append, stop))
        await _wait_for(lambda: source.stats.baselines == 1)
        bus.feed(_signal("Result"))
        bus.feed(_signal("SubState"))
        await _wait_for(lambda: source.stats.signals_ignored == 2)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        assert appended == []
        return source

    source = asyncio.run(scenario())
    assert source.stats.signals == 2
    assert source.stats.appended == 0


def test_reconnect_resync_reports_gap_transition() -> None:
    async def scenario() -> tuple[DbusUnitsSource, list[PublishRequest]]:
        first = FakeBus(snapshots={UNIT: _snap("active")})
        second = FakeBus(snapshots={UNIT: _snap("failed", result="signal")})
        buses = iter([first, second])
        source = DbusUnitsSource([UNIT], bus_factory=lambda: next(buses))
        appended: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(appended.append, stop))
        await _wait_for(lambda: source.stats.baselines == 1)
        first.disconnect()
        await _wait_for(lambda: len(appended) == 1)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        return source, appended

    source, appended = asyncio.run(scenario())
    assert [request.event.type for request in appended] == ["omega.job.failed"]
    assert appended[0].event.data["reason"] == "systemd-result:signal"
    assert source.stats.reconnects == 1
    assert source.stats.reconciled_events == 1


def test_reconnect_resync_without_change_counts_only() -> None:
    async def scenario() -> DbusUnitsSource:
        first = FakeBus(snapshots={UNIT: _snap("active")})
        second = FakeBus(snapshots={UNIT: _snap("active")})
        buses = iter([first, second])
        source = DbusUnitsSource([UNIT], bus_factory=lambda: next(buses))
        appended: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(appended.append, stop))
        await _wait_for(lambda: source.stats.baselines == 1)
        first.disconnect()
        await _wait_for(lambda: source.stats.reconciled_without_event >= 1)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        assert appended == []
        return source

    source = asyncio.run(scenario())
    assert source.stats.reconciled_events == 0


def test_permission_denied_degrades_and_idles() -> None:
    async def scenario() -> DbusUnitsSource:
        bus = FakeBus(subscribe_error=BusPermissionError("denied"))
        source = DbusUnitsSource([UNIT], bus_factory=lambda: bus)
        appended: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(appended.append, stop))
        await _wait_for(lambda: source.stats.degraded)
        # Still running (idling), not crashed, not retrying.
        assert not task.done()
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        assert appended == []
        return source

    source = asyncio.run(scenario())
    assert source.stats.state == "degraded"
    assert source.stats.degraded_reason == "BusPermissionError"
    assert source.status["degraded"] is True


def test_unconfigured_source_is_inert() -> None:
    async def scenario() -> DbusUnitsSource:
        def forbidden_factory() -> FakeBus:
            raise AssertionError("bus factory must not be called")

        source = DbusUnitsSource([], bus_factory=forbidden_factory)
        stop = asyncio.Event()
        task = asyncio.create_task(source.run([].append, stop))
        await _wait_for(lambda: source.stats.state == "unconfigured")
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        return source

    source = asyncio.run(scenario())
    assert source.stats.appended == 0


def test_missing_unit_baselines_inactive_then_reports() -> None:
    async def scenario() -> list[PublishRequest]:
        bus = FakeBus(snapshots={})
        source = DbusUnitsSource([UNIT], bus_factory=lambda: bus)
        appended: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(appended.append, stop))
        await _wait_for(lambda: source.stats.missing_units >= 1)
        bus.feed(_state_signal("activating", InvocationID="inv-1"))
        await _wait_for(lambda: len(appended) == 1)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        return appended

    appended = asyncio.run(scenario())
    assert [request.event.type for request in appended] == ["omega.job.started"]


def test_signal_values_win_over_stale_snapshot() -> None:
    """Regression: transitions are mapped from signal values, not reads.

    The snapshot stays at the baseline forever (the read races ahead in
    production); the signal sequence alone must produce started ->
    cancelled for a deliberate stop, with the invocation job id.
    """

    async def scenario() -> list[PublishRequest]:
        bus = FakeBus(snapshots={UNIT: _snap("inactive")})
        source = DbusUnitsSource([UNIT], bus_factory=lambda: bus)
        appended: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(appended.append, stop))
        await _wait_for(lambda: source.stats.baselines == 1)
        bus.feed(_state_signal("activating", InvocationID="inv-7"))
        bus.feed(_state_signal("active"))
        bus.feed(_state_signal("deactivating"))
        bus.feed(_state_signal("inactive", Result="success"))
        await _wait_for(lambda: len(appended) == 2)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        return appended

    appended = asyncio.run(scenario())
    assert [request.event.type for request in appended] == [
        "omega.job.started",
        "omega.job.cancelled",
    ]
    assert {request.key for request in appended} == {f"{UNIT}:inv-7"}
    assert appended[1].event.data["reason"] == "unit-stopped"


def test_units_from_env_parsing() -> None:
    assert units_from_env({}) == []
    assert units_from_env({"OMEGA_EVENTSTREAM_LEAF_DBUS_UNITS": ""}) == []
    assert units_from_env(
        {"OMEGA_EVENTSTREAM_LEAF_DBUS_UNITS": '["a.service", "b.service"]'}
    ) == ["a.service", "b.service"]
    with pytest.raises(ValueError, match="JSON list"):
        units_from_env({"OMEGA_EVENTSTREAM_LEAF_DBUS_UNITS": '{"a": 1}'})
    with pytest.raises(ValueError, match="JSON list"):
        units_from_env({"OMEGA_EVENTSTREAM_LEAF_DBUS_UNITS": "[1, 2]"})


def test_no_polling_constructs_in_dbus_source() -> None:
    text = _DBUS_SOURCE.read_text(encoding="utf-8")
    assert "asyncio.sleep" not in text
    assert "time.sleep" not in text
    assert "call_later" not in text
    assert "Timer(" not in text


def test_daemon_stays_healthy_with_degraded_dbus_source(tmp_path: Path) -> None:
    from omega_prime.eventstream.adapters.memory import ManualClock, MemoryEventBus
    from omega_prime.eventstream.config import EventStreamConfig
    from omega_prime.eventstream.leaf.daemon import LeafDaemon

    async def scenario() -> int:
        bus = FakeBus(subscribe_error=BusPermissionError("denied"))
        source = DbusUnitsSource([UNIT], bus_factory=lambda: bus)
        daemon = LeafDaemon(
            EventStreamConfig(),
            tmp_path / "outbox.sqlite3",
            bus_factory=lambda _outbox: MemoryEventBus(
                clock=ManualClock(datetime.now(UTC))
            ),
            sources=[source],
        )
        task = asyncio.create_task(daemon.run())
        await _wait_for(lambda: source.stats.degraded)
        daemon.request_stop()
        return await asyncio.wait_for(task, timeout=10.0)

    assert asyncio.run(scenario()) == 0


def test_connection_error_retries_subscribe() -> None:
    async def scenario() -> DbusUnitsSource:
        failing = FakeBus(subscribe_error=BusConnectionError("down"))
        working = FakeBus(snapshots={UNIT: _snap("inactive")})
        buses = iter([failing, working])
        source = DbusUnitsSource([UNIT], bus_factory=lambda: next(buses))
        stop = asyncio.Event()
        task = asyncio.create_task(source.run([].append, stop))
        await _wait_for(lambda: working.subscribed == [UNIT])
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        return source

    source = asyncio.run(scenario())
    assert source.stats.degraded is False
    assert source.stats.state == "live"
