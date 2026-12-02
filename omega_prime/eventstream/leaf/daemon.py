"""Leaf daemon: one outbox, one bus, an explicit source registry.

The daemon owns a SQLiteOutbox and a PulsarEventBus (role omega-vps-leaf)
and runs the library's event-woken relay: appending to the outbox or a
client connected callback wakes the relay. Sources register through
``SOURCE_REGISTRY`` — one explicit list, no plugin discovery. Plans
106-02/106-03 add source modules against this seam.

Graceful shutdown (SIGTERM/SIGINT via :func:`run_leaf`, or
:meth:`LeafDaemon.request_stop`): stop sources, take one final relay
pass, then close bus and outbox. An unclean drain — pending rows left or
a relay failure — is reflected in the exit code.
"""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Callable, Iterable
from contextlib import suppress
from pathlib import Path
from typing import Protocol

from omega_prime.eventstream.config import EventStreamConfig
from omega_prime.eventstream.envelope import PublishRequest
from omega_prime.eventstream.leaf import LEAF_PRODUCER_NAME
from omega_prime.eventstream.leaf.credential_watch import CredentialWatchSource
from omega_prime.eventstream.leaf.dbus_units import DbusUnitsSource
from omega_prime.eventstream.leaf.journald import JournaldSource
from omega_prime.eventstream.outbox import OutboxRecord, SQLiteOutbox
from omega_prime.eventstream.ports import Publisher

AppendFn = Callable[[PublishRequest], OutboxRecord]
BusFactory = Callable[[SQLiteOutbox], Publisher]

OUTBOX_ENV = "OMEGA_EVENTSTREAM_LEAF_OUTBOX"
PRODUCER_ENV = "OMEGA_EVENTSTREAM_LEAF_PRODUCER"


class LeafSource(Protocol):
    """A push-stream feed source registered with the leaf daemon."""

    name: str

    async def run(self, append: AppendFn, stop: asyncio.Event) -> None:
        """Produce into ``append`` until ``stop`` is set."""
        ...


class JobWrapperSource:
    """The job-wrapper source (plan 106-01's only source).

    Wrapped jobs append out-of-process: ``omega eventstream wrap`` writes
    to the same outbox file this daemon relays, so the in-daemon half has
    no autonomous events to produce and simply holds the registration
    slot plans 106-02/106-03 extend.
    """

    name = "job-wrapper"

    async def run(self, append: AppendFn, stop: asyncio.Event) -> None:
        await stop.wait()


#: The explicit source registry: name -> source factory. No discovery.
SOURCE_REGISTRY: dict[str, Callable[[], LeafSource]] = {
    JobWrapperSource.name: JobWrapperSource,
    JournaldSource.name: JournaldSource,
    CredentialWatchSource.name: CredentialWatchSource.from_environment,
    DbusUnitsSource.name: DbusUnitsSource.from_environment,
}


def default_sources() -> list[LeafSource]:
    """Instantiate every registered source in registry order."""
    return [factory() for factory in SOURCE_REGISTRY.values()]


def resolve_outbox_path(explicit: str | None = None) -> Path:
    """Outbox path: explicit argument, then env, then the operator default."""
    chosen = explicit or os.environ.get(OUTBOX_ENV)
    if chosen:
        return Path(chosen).expanduser()
    return Path.home() / ".omega-prime" / "leaf-outbox.sqlite3"


def resolve_producer_name() -> str:
    """Producer identity: env override, else the leaf's declared name."""
    return os.environ.get(PRODUCER_ENV) or LEAF_PRODUCER_NAME


def _pulsar_bus_factory(config: EventStreamConfig) -> BusFactory:
    def build(outbox: SQLiteOutbox) -> Publisher:
        from omega_prime.eventstream.adapters.pulsar import PulsarEventBus

        return PulsarEventBus(
            config,
            acknowledged_watermark=lambda _topic, _name: outbox.initial_sequence_id,
            relay_wake=outbox.notify_reconnected,
        )

    return build


class LeafDaemon:
    """Owns the leaf's outbox, bus and sources for one process lifetime."""

    def __init__(
        self,
        config: EventStreamConfig,
        outbox_path: Path,
        *,
        producer_name: str = LEAF_PRODUCER_NAME,
        bus_factory: BusFactory | None = None,
        sources: Iterable[LeafSource] | None = None,
    ) -> None:
        self._config = config
        self._outbox_path = outbox_path
        self._producer_name = producer_name
        self._bus_factory = bus_factory or _pulsar_bus_factory(config)
        self._sources = list(sources) if sources is not None else default_sources()
        self._stop = asyncio.Event()
        self._outbox: SQLiteOutbox | None = None

    @property
    def outbox(self) -> SQLiteOutbox | None:
        """The live outbox while the daemon runs (None before/after)."""
        return self._outbox

    def request_stop(self) -> None:
        """Ask the daemon to drain and exit; safe from signal handlers."""
        self._stop.set()

    def _append(self, outbox: SQLiteOutbox, request: PublishRequest) -> OutboxRecord:
        with outbox.transaction() as connection:
            return outbox.append(connection, request)

    async def run(self) -> int:
        """Run until stop is requested; 0 on a clean drain, 1 otherwise."""
        self._outbox_path.parent.mkdir(parents=True, exist_ok=True)
        outbox = SQLiteOutbox(
            self._outbox_path,
            producer_name=self._producer_name,
            config=self._config,
        )
        self._outbox = outbox
        # Sources that consume outbox state (the journald follower's
        # pressure seam) bind to the live outbox before they start.
        for source in self._sources:
            bind_outbox = getattr(source, "bind_outbox", None)
            if callable(bind_outbox):
                bind_outbox(outbox)
        bus = self._bus_factory(outbox)
        relay_task = asyncio.create_task(outbox.serve(bus))

        def append(request: PublishRequest) -> OutboxRecord:
            return self._append(outbox, request)

        source_tasks = [
            asyncio.create_task(source.run(append, self._stop))
            for source in self._sources
        ]
        clean = True
        try:
            await self._stop.wait()
        finally:
            for task in source_tasks:
                task.cancel()
            if source_tasks:
                results = await asyncio.gather(*source_tasks, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception) and not isinstance(
                        result, asyncio.CancelledError
                    ):
                        clean = False
            # Stop the relay before the final drain: serve() may be
            # mid-pass holding the relay lock inside a long client
            # operation (producer creation retries run to the client
            # operation timeout), and a final relay_once queued behind
            # that lock would stall shutdown past any caller's patience.
            # Cancelling first is safe — an interrupted send leaves its
            # row pending, and the final pass below retries it.
            relay_task.cancel()
            with suppress(asyncio.CancelledError):
                await relay_task
            if (
                relay_task.done()
                and not relay_task.cancelled()
                and relay_task.exception() is not None
            ):
                clean = False
            try:
                await outbox.relay_once(bus)
            except Exception:
                clean = False
            try:
                if await outbox.pending():
                    clean = False
            except Exception:
                clean = False
            await bus.close()
            self._outbox = None
        return 0 if clean else 1


def run_leaf(
    config: EventStreamConfig,
    outbox_path: Path,
    *,
    producer_name: str = LEAF_PRODUCER_NAME,
) -> int:
    """Run the leaf daemon with SIGTERM/SIGINT wired to a graceful drain."""
    daemon = LeafDaemon(config, outbox_path, producer_name=producer_name)

    async def _serve() -> int:
        loop = asyncio.get_running_loop()
        for name in (signal.SIGTERM, signal.SIGINT):
            with suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(name, daemon.request_stop)
        return await daemon.run()

    return asyncio.run(_serve())
