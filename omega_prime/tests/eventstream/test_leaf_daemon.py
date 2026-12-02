"""Leaf daemon tests: relay lifecycle, registry seam, shutdown drain."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from omega_prime.eventstream.adapters.memory import ManualClock, MemoryEventBus
from omega_prime.eventstream.config import EventStreamConfig
from omega_prime.eventstream.envelope import PublishRequest
from omega_prime.eventstream.leaf import LEAF_PRODUCER_NAME
from omega_prime.eventstream.leaf.daemon import (
    SOURCE_REGISTRY,
    LeafDaemon,
    default_sources,
)
from omega_prime.eventstream.leaf.wrapper import job_event
from omega_prime.eventstream.outbox import OutboxRecord, SQLiteOutbox

_DAEMON_SOURCE = (
    Path(__file__).resolve().parents[2] / "eventstream" / "leaf" / "daemon.py"
)
_WRAPPER_SOURCE = (
    Path(__file__).resolve().parents[2] / "eventstream" / "leaf" / "wrapper.py"
)


def _job_request(job_id: str) -> PublishRequest:
    event = job_event(
        "omega.job.queued",
        {
            "job_id": job_id,
            "actor": LEAF_PRODUCER_NAME,
            "state": "queued",
            "queue": "true",
        },
        job_id=job_id,
        now=datetime.now(UTC),
    )
    return PublishRequest(
        event=event,
        topic="persistent://omega/job/lifecycle",
        key=job_id,
        sequence_id=0,
        producer_name=LEAF_PRODUCER_NAME,
    )


def _append(outbox: SQLiteOutbox, request: PublishRequest) -> OutboxRecord:
    with outbox.transaction() as connection:
        return outbox.append(connection, request)


async def _wait_for(predicate: Any, *, timeout: float = 10.0) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=timeout)


def test_registry_contains_the_declared_sources() -> None:
    assert set(SOURCE_REGISTRY) == {
        "job-wrapper",
        "journald",
        "credential-watch",
        "dbus-units",
    }
    assert [source.name for source in default_sources()] == [
        "job-wrapper",
        "journald",
        "credential-watch",
        "dbus-units",
    ]


def test_append_wakes_relay_and_shutdown_drains_clean(tmp_path: Path) -> None:
    async def scenario() -> None:
        bus = MemoryEventBus(clock=ManualClock(datetime.now(UTC)))
        subscriber = await bus.subscribe(
            "persistent://omega/job/lifecycle",
            "leaf-daemon-test",
            subscription_type="Shared",
            initial_position="Earliest",
        )
        daemon = LeafDaemon(
            EventStreamConfig(),
            tmp_path / "outbox.sqlite3",
            bus_factory=lambda _outbox: bus,
            sources=[],
        )
        task = asyncio.create_task(daemon.run())
        await _wait_for(lambda: daemon.outbox is not None)
        assert daemon.outbox is not None
        record = _append(daemon.outbox, _job_request("job-wake"))
        await _wait_for(
            lambda: (
                daemon.outbox is not None
                and daemon.outbox.acknowledged_watermark >= record.sequence_id
            )
        )
        delivery = await asyncio.wait_for(subscriber.receive(), timeout=10.0)
        assert delivery.event.id == record.event_id
        await delivery.acknowledge()
        daemon.request_stop()
        assert await asyncio.wait_for(task, timeout=10.0) == 0
        await subscriber.close()

    asyncio.run(scenario())


class _FakeSource:
    name = "fake-source"

    def __init__(self) -> None:
        self.appended = False

    async def run(self, append: Any, stop: asyncio.Event) -> None:
        append(_job_request("job-from-source"))
        self.appended = True
        await stop.wait()


def test_registry_seam_carries_a_second_source(tmp_path: Path) -> None:
    async def scenario() -> None:
        bus = MemoryEventBus(clock=ManualClock(datetime.now(UTC)))
        fake = _FakeSource()
        daemon = LeafDaemon(
            EventStreamConfig(),
            tmp_path / "outbox.sqlite3",
            bus_factory=lambda _outbox: bus,
            sources=[fake],
        )
        task = asyncio.create_task(daemon.run())
        await _wait_for(lambda: fake.appended)
        await _wait_for(
            lambda: (
                daemon.outbox is not None and daemon.outbox.acknowledged_watermark >= 1
            )
        )
        daemon.request_stop()
        assert await asyncio.wait_for(task, timeout=10.0) == 0

    asyncio.run(scenario())


class _FailingPublisher:
    async def publish(self, request: PublishRequest) -> Any:
        raise RuntimeError("broker unreachable")

    async def close(self) -> None:
        return None


def test_unclean_drain_is_reflected_in_the_exit_code(tmp_path: Path) -> None:
    async def scenario() -> None:
        daemon = LeafDaemon(
            EventStreamConfig(),
            tmp_path / "outbox.sqlite3",
            bus_factory=lambda _outbox: _FailingPublisher(),
            sources=[],
        )
        task = asyncio.create_task(daemon.run())
        await _wait_for(lambda: daemon.outbox is not None)
        assert daemon.outbox is not None
        _append(daemon.outbox, _job_request("job-stranded"))
        daemon.request_stop()
        assert await asyncio.wait_for(task, timeout=30.0) == 1
        outbox = SQLiteOutbox(
            tmp_path / "outbox.sqlite3",
            producer_name=LEAF_PRODUCER_NAME,
            config=EventStreamConfig(),
        )
        assert await outbox.pending()

    asyncio.run(scenario())


def test_no_polling_constructs_in_the_leaf_modules() -> None:
    for path in (_DAEMON_SOURCE, _WRAPPER_SOURCE):
        text = path.read_text(encoding="utf-8")
        assert "asyncio.sleep" not in text, path.name
        assert "time.sleep" not in text, path.name
        assert "call_later" not in text, path.name
        assert "Timer(" not in text, path.name
        assert "sleep(" not in text, path.name


def test_cli_leaf_and_wrap_are_lazy_and_functional(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from omega_prime.engine.cli import main as engine_main

    outbox_path = tmp_path / "cli-outbox.sqlite3"
    monkeypatch.setenv("OMEGA_EVENTSTREAM_LEAF_OUTBOX", str(outbox_path))
    assert engine_main(["eventstream", "wrap", "--", "/bin/sh", "-c", "exit 0"]) == 0
    assert engine_main(["eventstream", "wrap", "--", "/bin/sh", "-c", "exit 7"]) == 7
    outbox = SQLiteOutbox(
        outbox_path,
        producer_name=LEAF_PRODUCER_NAME,
        config=EventStreamConfig(),
    )

    async def types() -> list[str]:
        return [record.event.type for record in await outbox.pending()]

    recorded: Sequence[str] = asyncio.run(types())
    assert list(recorded) == [
        "omega.job.queued",
        "omega.job.started",
        "omega.job.succeeded",
        "omega.job.queued",
        "omega.job.started",
        "omega.job.failed",
    ]
