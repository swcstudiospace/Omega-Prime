"""systemd unit-state source: D-Bus PropertiesChanged -> omega.job.*.

The source subscribes to systemd's D-Bus ``PropertiesChanged`` signals
for a configured list of units and turns ``ActiveState`` transitions
into job lifecycle events. It is a subscription, never a poll: each
signal carries the transition's new property values, and the
transition is mapped from those values — a snapshot read at signal
time could race ahead and collapse two transitions into one (a fast
failure losing its ``started``, a deliberate stop misread as a clean
exit), which the live deployment demonstrated before this design was
corrected. Property snapshots (``GetAll``, a read) happen once per
(re)subscribe, to reconcile state that changed while the bus
connection was down.

Mapping table (previous -> current ``ActiveState``, asserted row by
row in the tests):

- ``activating-started``: entering ``activating`` opens a run ->
  ``omega.job.started`` (worker ``systemd``).
- ``oneshot-succeeded``: ``activating`` -> ``active`` for a
  ``Type=oneshot`` unit -> ``omega.job.succeeded``; the run is complete
  when a oneshot reaches active. For every other unit type ``active``
  means *running*, not finished, and emits nothing.
- ``entered-failed``: entering ``failed`` -> ``omega.job.failed`` with
  the systemd ``Result`` class as the reason.
- ``stopped-cancelled``: ``deactivating`` -> ``inactive`` ->
  ``omega.job.cancelled`` (reason ``unit-stopped``): the unit was
  deliberately taken down.
- ``clean-exit-succeeded``: ``active``/``activating`` -> ``inactive``
  with ``Result`` success (or unreported) -> ``omega.job.succeeded``:
  the unit's process finished cleanly without a stop request.
- ``error-exit-failed``: ``active``/``activating`` -> ``inactive``
  with a non-success ``Result`` -> ``omega.job.failed``.
- ``observed``: every other transition (entering ``deactivating`` or
  ``reloading``, ``active`` for non-oneshot types, leaving ``failed``,
  repeats) is counted, never guessed into an event.

Job identity: one activation of one unit is one job, keyed by the
taxonomy's ``job_id`` rule. The job id is ``<unit>:<InvocationID>``
when systemd reports an invocation id for the run, else a per-unit
run counter minted by the source; the id minted at ``started`` is
reused for the run's terminal event. Event ids are a hash of the
transition, so a resync that replays a transition the live path
already reported dedupes downstream instead of double-reporting.

Degraded mode (operator decision 3): if the bus refuses the
subscription (permission denied), the source marks itself degraded on
:attr:`DbusUnitsSource.stats` and idles until stopped — the daemon
and its other sources keep running, nothing crash-loops, and no
privilege is ever requested twice in a loop. Recovery is a daemon
restart after the operator grants the privilege. Connection-level
failures (bus down, connection dropped) are different: they
resubscribe with bounded decorrelated-jitter waits and reconcile on
reconnect, as the journald follower respawns its stream.

The bus sits behind the narrow :class:`UnitBus` protocol so tests
drive signal sequences without a bus. The production binding is
jeepney (a small pure-Python D-Bus client with a native asyncio
transport), imported lazily inside the binding: dbus-python is not
present in the leaf's virtualenv and needs a compiled extension,
while a hand-rolled sd-bus ctypes layer would re-implement the whole
D-Bus message layer for one subscription. The binding only ever
reads: ``Subscribe``/``LoadUnit``/``GetAll``/``AddMatch`` — no method
that changes unit state exists in it (T-106-12).

Configuration is deployment data: ``OMEGA_EVENTSTREAM_LEAF_DBUS_UNITS``
holds a JSON list of unit names in the leaf's env file. Absent or
empty means the source runs inert.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from omega_prime.eventstream.backoff import decorrelated_jitter
from omega_prime.eventstream.envelope import CloudEvent, PublishRequest
from omega_prime.eventstream.leaf import LEAF_PRODUCER_NAME
from omega_prime.eventstream.taxonomy import (
    derive_key,
    get_event_type,
    schema_uri_for_type,
)

SOURCE_URI = "urn:omega:eventstream:leaf-dbus-units"
UNITS_ENV = "OMEGA_EVENTSTREAM_LEAF_DBUS_UNITS"
WORKER = "systemd"

Clock = Callable[[], datetime]
AppendFn = Callable[[PublishRequest], Any]
_RESULT_CLASS = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")


class BusPermissionError(Exception):
    """The bus refused the subscription (authorization denied)."""


class BusConnectionError(Exception):
    """The bus connection failed or dropped (transient, reconnectable)."""


class UnitNotLoadedError(Exception):
    """The named unit does not exist or is not loaded."""


@dataclass(frozen=True)
class UnitSnapshot:
    """One unit's relevant properties at a moment in time."""

    unit: str
    active_state: str
    sub_state: str = ""
    invocation_id: str = ""
    unit_type: str | None = None
    result: str | None = None


@dataclass(frozen=True)
class UnitUpdate:
    """One PropertiesChanged signal: changed names and their new values."""

    unit: str
    changed: frozenset[str]
    values: Mapping[str, Any] = field(default_factory=dict)


class UnitBus(Protocol):
    """The narrow D-Bus surface the source consumes (subscribe + read)."""

    async def subscribe(self, units: Sequence[str]) -> None:
        """Connect, subscribe to unit signals; raises on denial/failure."""
        ...

    async def snapshot(self, unit: str) -> UnitSnapshot:
        """Read the unit's current properties (UnitNotLoadedError if gone)."""
        ...

    def updates(self) -> AsyncIterator[UnitUpdate]:
        """Yield signal updates; ending or raising means disconnect."""
        ...

    async def close(self) -> None:
        """Release the connection (best effort)."""
        ...


BusFactory = Callable[[], UnitBus]


@dataclass(frozen=True)
class TransitionRow:
    """One row of the ActiveState transition -> event mapping table."""

    name: str
    disposition: str  # an event type, or "observed"
    note: str


TRANSITION_TABLE: tuple[TransitionRow, ...] = (
    TransitionRow(
        name="activating-started",
        disposition="omega.job.started",
        note="Entering activating opens a run.",
    ),
    TransitionRow(
        name="entered-active-started",
        disposition="omega.job.started",
        note=(
            "A service entering active from a not-running state started, "
            "even when no activating transit was signaled first (systemd "
            "can coalesce it for fast-starting units)."
        ),
    ),
    TransitionRow(
        name="oneshot-succeeded",
        disposition="omega.job.succeeded",
        note="A oneshot unit is complete when it reaches active.",
    ),
    TransitionRow(
        name="entered-failed",
        disposition="omega.job.failed",
        note="Entering failed ends the run with systemd's Result class.",
    ),
    TransitionRow(
        name="stopped-cancelled",
        disposition="omega.job.cancelled",
        note="Deactivating -> inactive is a deliberate stop completing.",
    ),
    TransitionRow(
        name="clean-exit-succeeded",
        disposition="omega.job.succeeded",
        note="Active/activating -> inactive with a success Result.",
    ),
    TransitionRow(
        name="error-exit-failed",
        disposition="omega.job.failed",
        note="Active/activating -> inactive with a non-success Result.",
    ),
    TransitionRow(
        name="observed",
        disposition="observed",
        note="Counted, never guessed into an event.",
    ),
)

_ROWS = {row.name: row for row in TRANSITION_TABLE}


def classify_transition(prev: UnitSnapshot, cur: UnitSnapshot) -> str:
    """Name the mapping-table row a transition falls under."""
    before, after = prev.active_state, cur.active_state
    if after == before:
        return "observed"
    if after == "activating":
        return "activating-started"
    if after == "failed":
        return "entered-failed"
    if after == "active" and before in {"activating", "inactive"}:
        if cur.unit_type == "oneshot":
            return "oneshot-succeeded"
        if before == "inactive":
            return "entered-active-started"
    if after == "active" and before == "failed" and cur.unit_type != "oneshot":
        return "entered-active-started"
    if after == "inactive" and before == "deactivating":
        return "stopped-cancelled"
    if after == "inactive" and before in {"active", "activating"}:
        if cur.result in {None, "", "success"}:
            return "clean-exit-succeeded"
        return "error-exit-failed"
    return "observed"


def _result_class(result: str | None) -> str:
    """Sanitize a systemd Result value to a reason class token."""
    if result and _RESULT_CLASS.fullmatch(result):
        return result
    return "unknown"


def _succeeded_ref(cur: UnitSnapshot) -> str:
    result_class = _result_class(cur.result)
    return f"systemd-result:{result_class if result_class != 'unknown' else 'success'}"


def map_transition(
    prev: UnitSnapshot, cur: UnitSnapshot, *, job_id: str
) -> tuple[str, tuple[tuple[str, dict[str, str]], ...]]:
    """Map one transition to (row name, ((event type, payload), ...))."""
    row_name = classify_transition(prev, cur)
    disposition = _ROWS[row_name].disposition
    base = {"job_id": job_id, "actor": LEAF_PRODUCER_NAME}
    events: tuple[tuple[str, dict[str, str]], ...]
    if disposition == "omega.job.started":
        events = ((disposition, {**base, "state": "started", "worker": WORKER}),)
    elif disposition == "omega.job.succeeded":
        events = (
            (
                disposition,
                {**base, "state": "succeeded", "result_ref": _succeeded_ref(cur)},
            ),
        )
    elif disposition == "omega.job.failed":
        events = (
            (
                disposition,
                {
                    **base,
                    "state": "failed",
                    "reason": f"systemd-result:{_result_class(cur.result)}",
                },
            ),
        )
    elif disposition == "omega.job.cancelled":
        events = (
            (disposition, {**base, "state": "cancelled", "reason": "unit-stopped"}),
        )
    else:
        events = ()
    return row_name, events


def dbus_job_event(
    event_type: str,
    data: dict[str, str],
    *,
    job_id: str,
    event_id: str,
    now: datetime,
) -> CloudEvent:
    """Build one taxonomy-valid omega.job.* CloudEvent keyed by job id."""
    return CloudEvent.model_validate(
        {
            "specversion": "1.0",
            "id": event_id,
            "source": SOURCE_URI,
            "type": event_type,
            "subject": job_id,
            "time": now,
            "datacontenttype": "application/json",
            "dataschema": schema_uri_for_type(event_type),
            "data": data,
            "omegakey": job_id,
        }
    )


def _merge_values(prev: UnitSnapshot, values: Mapping[str, Any]) -> UnitSnapshot:
    """Apply a signal's changed property values onto the cached snapshot."""

    def text(name: str, current: str | None) -> str | None:
        value = values.get(name)
        return value if isinstance(value, str) else current

    invocation = prev.invocation_id
    raw_invocation = values.get("InvocationID")
    if isinstance(raw_invocation, bytes):
        invocation = raw_invocation.hex()
    elif isinstance(raw_invocation, str):
        invocation = raw_invocation
    active = values.get("ActiveState")
    sub = values.get("SubState")
    return UnitSnapshot(
        unit=prev.unit,
        active_state=active if isinstance(active, str) else prev.active_state,
        sub_state=sub if isinstance(sub, str) else prev.sub_state,
        invocation_id=invocation,
        unit_type=text("Type", prev.unit_type),
        result=text("Result", prev.result),
    )


def _event_id(prev: UnitSnapshot, cur: UnitSnapshot) -> str:
    material = ":".join(
        (
            "dbus-units",
            cur.unit,
            cur.invocation_id,
            prev.active_state,
            cur.active_state,
            cur.result or "",
        )
    )
    return hashlib.sha256(material.encode()).hexdigest()


def job_request(
    event_type: str,
    data: dict[str, str],
    *,
    event_id: str,
    now: datetime,
) -> PublishRequest:
    """Build the PublishRequest for one job event (key from taxonomy)."""
    key = derive_key(event_type, data)
    event = dbus_job_event(event_type, data, job_id=key, event_id=event_id, now=now)
    return PublishRequest(
        event=event,
        topic=get_event_type(event_type).topic,
        key=key,
        sequence_id=0,
        producer_name=LEAF_PRODUCER_NAME,
    )


@dataclass
class DbusStats:
    """Counters and state for everything the source saw and did."""

    appended: int = 0
    by_type: dict[str, int] = field(default_factory=dict)
    signals: int = 0
    signals_ignored: int = 0
    unmapped_transitions: int = 0
    reconciled_events: int = 0
    reconciled_without_event: int = 0
    baselines: int = 0
    missing_units: int = 0
    reconnects: int = 0
    append_errors: int = 0
    degraded: bool = False
    degraded_reason: str | None = None
    state: str = "unconfigured"  # unconfigured | connecting | live | degraded


def units_from_env(
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Parse the watched-unit list (JSON in the env).

    Absent/empty means the source runs inert. Malformed content raises:
    an operator configuration error should be loud at daemon startup,
    not a silently unwatched unit list.
    """
    env = os.environ if environ is None else environ
    raw = env.get(UNITS_ENV)
    if not raw:
        return []
    parsed = json.loads(raw)
    if not isinstance(parsed, list) or not all(
        isinstance(item, str) and item for item in parsed
    ):
        raise ValueError(f"{UNITS_ENV} must be a JSON list of unit names")
    return list(parsed)


async def _wait_or_stop(stop: asyncio.Event, delay: float) -> bool:
    """Wait ``delay`` (a bounded backoff) or until stop; True if stopped."""
    if stop.is_set():
        return True
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay)
    except TimeoutError:
        return False
    return True


class DbusUnitsSource:
    """Push-stream source: systemd unit states -> outbox job events."""

    name = "dbus-units"

    def __init__(
        self,
        units: Sequence[str] = (),
        *,
        bus_factory: BusFactory | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._units = list(units)
        self._bus_factory = bus_factory or JeepneyUnitBus
        self._clock = clock or (lambda: datetime.now(UTC))
        self.stats = DbusStats()
        self._cache: dict[str, UnitSnapshot] = {}
        self._open_jobs: dict[str, str] = {}
        self._run_counters: dict[str, int] = {}

    @classmethod
    def from_environment(cls) -> DbusUnitsSource:
        """Build the source from the leaf's env contract (registry factory)."""
        return cls(units_from_env())

    @property
    def status(self) -> dict[str, Any]:
        """Daemon-visible source status: state, degradation, watched units."""
        return {
            "state": self.stats.state,
            "degraded": self.stats.degraded,
            "degraded_reason": self.stats.degraded_reason,
            "units": list(self._units),
        }

    def _job_id_for(self, cur: UnitSnapshot, *, opening: bool) -> str:
        """Resolve the job id for a run, pairing started with its terminal."""
        if opening:
            if cur.invocation_id:
                job_id = f"{cur.unit}:{cur.invocation_id}"
            else:
                count = self._run_counters.get(cur.unit, 0) + 1
                self._run_counters[cur.unit] = count
                job_id = f"{cur.unit}:run-{count}"
            self._open_jobs[cur.unit] = job_id
            return job_id
        opened = self._open_jobs.pop(cur.unit, None)
        if opened is not None:
            return opened
        if cur.invocation_id:
            return f"{cur.unit}:{cur.invocation_id}"
        count = self._run_counters.get(cur.unit, 0) + 1
        self._run_counters[cur.unit] = count
        return f"{cur.unit}:run-{count}"

    def _apply_transition(
        self,
        append: AppendFn,
        prev: UnitSnapshot,
        cur: UnitSnapshot,
        *,
        reconciled: bool,
    ) -> None:
        """Map one transition and append its events (failures counted)."""
        row_name = classify_transition(prev, cur)
        disposition = _ROWS[row_name].disposition
        if disposition == "observed":
            self.stats.unmapped_transitions += 1
            if reconciled:
                self.stats.reconciled_without_event += 1
            return
        opening = disposition == "omega.job.started"
        job_id = self._job_id_for(cur, opening=opening)
        _, events = map_transition(prev, cur, job_id=job_id)
        for event_type, data in events:
            request = job_request(
                event_type,
                data,
                event_id=_event_id(prev, cur),
                now=self._clock(),
            )
            try:
                append(request)
            except Exception:
                # A failed append must not wedge the feed: count it and
                # advance, like the journald follower's poison-pill guard.
                self.stats.append_errors += 1
                continue
            self.stats.appended += 1
            self.stats.by_type[event_type] = self.stats.by_type.get(event_type, 0) + 1
            if reconciled:
                self.stats.reconciled_events += 1

    async def _snapshot_or_inactive(self, bus: UnitBus, unit: str) -> UnitSnapshot:
        try:
            return await bus.snapshot(unit)
        except UnitNotLoadedError:
            self.stats.missing_units += 1
            return UnitSnapshot(unit=unit, active_state="inactive")

    async def _resync(self, append: AppendFn, bus: UnitBus) -> None:
        """Reconcile cached states against fresh snapshots (event-driven)."""
        for unit in self._units:
            current = await self._snapshot_or_inactive(bus, unit)
            previous = self._cache.get(unit)
            if previous is None:
                self._cache[unit] = current
                self.stats.baselines += 1
                continue
            if current.active_state != previous.active_state:
                self._apply_transition(append, previous, current, reconciled=True)
            else:
                self.stats.reconciled_without_event += 1
            self._cache[unit] = current

    async def _on_signal(
        self, append: AppendFn, bus: UnitBus, update: UnitUpdate
    ) -> None:
        self.stats.signals += 1
        if "ActiveState" not in update.changed:
            self.stats.signals_ignored += 1
            return
        previous = self._cache.get(update.unit)
        if previous is None:
            current = await self._snapshot_or_inactive(bus, update.unit)
            self._cache[update.unit] = current
            self.stats.baselines += 1
            return
        current = _merge_values(previous, update.values)
        if current.active_state != previous.active_state:
            self._apply_transition(append, previous, current, reconciled=False)
        self._cache[update.unit] = current

    async def _session(self, append: AppendFn, bus: UnitBus) -> None:
        """One bus session: resync, then map signals until disconnect."""
        await self._resync(append, bus)
        async for update in bus.updates():
            await self._on_signal(append, bus, update)
        raise BusConnectionError("bus update stream ended")

    async def run(self, append: AppendFn, stop: asyncio.Event) -> None:
        """Produce into ``append`` until ``stop`` is set; never raises out."""
        if not self._units:
            self.stats.state = "unconfigured"
            await stop.wait()
            return
        delay = 1.0
        while not stop.is_set():
            bus = self._bus_factory()
            try:
                await bus.subscribe(self._units)
            except BusPermissionError as exc:
                # Designed degraded mode: report and idle; no retry loop,
                # no crash-loop, other sources unaffected.
                self.stats.degraded = True
                self.stats.degraded_reason = type(exc).__name__
                self.stats.state = "degraded"
                await stop.wait()
                return
            except BusConnectionError:
                self.stats.state = "connecting"
                if await _wait_or_stop(stop, delay):
                    return
                delay = decorrelated_jitter(delay)
                continue
            self.stats.state = "live"
            delay = 1.0
            session = asyncio.create_task(self._session(append, bus))
            stop_wait = asyncio.create_task(stop.wait())
            try:
                await asyncio.wait(
                    {session, stop_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for task in (session, stop_wait):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(session, stop_wait, return_exceptions=True)
                await bus.close()
            if stop.is_set():
                return
            # The session ended without a stop request: the bus dropped.
            # Any session failure is treated as a connection failure —
            # this source must never crash the daemon.
            self.stats.reconnects += 1
            self.stats.state = "connecting"
            if await _wait_or_stop(stop, delay):
                return
            delay = decorrelated_jitter(delay)


# ---------------------------------------------------------------------------
# Production binding: jeepney over the system bus (lazily imported).
# ---------------------------------------------------------------------------

_SYSTEMD_BUS_NAME = "org.freedesktop.systemd1"
_MANAGER_PATH = "/org/freedesktop/systemd1"
_UNIT_INTERFACE = "org.freedesktop.systemd1.Unit"
_SERVICE_INTERFACE = "org.freedesktop.systemd1.Service"
_PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
_PERMISSION_ERRORS = frozenset(
    {
        "org.freedesktop.DBus.Error.AccessDenied",
        "org.freedesktop.DBus.Error.InteractiveAuthorizationRequired",
        "org.freedesktop.DBus.Error.AuthFailed",
    }
)
_NO_SUCH_UNIT = "org.freedesktop.systemd1.NoSuchUnit"


class _ErrorReply(Exception):
    """A D-Bus error reply, carrying its error name."""

    def __init__(self, error_name: str) -> None:
        super().__init__(error_name)
        self.error_name = error_name


def _unwrap_variant(value: Any) -> Any:
    """jeepney decodes a variant as a (signature, value) pair; unwrap it."""
    if (
        isinstance(value, tuple)
        and len(value) == 2
        and isinstance(value[0], str)
        and len(value[0]) <= 4
    ):
        return value[1]
    return value


def _props_map(body: Any) -> dict[str, Any]:
    """Decode a GetAll reply body into a plain property mapping."""
    if not isinstance(body, tuple) or not body or not isinstance(body[0], dict):
        return {}
    return {str(key): _unwrap_variant(val) for key, val in body[0].items()}


def _invocation_hex(value: Any) -> str:
    """InvocationID arrives as raw bytes (ay); render it as hex text."""
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, (list, tuple)):
        try:
            return bytes(int(item) for item in value).hex()
        except (TypeError, ValueError):
            return ""
    return ""


class JeepneyUnitBus:
    """UnitBus over jeepney: Subscribe + per-unit match rules, reads only."""

    def __init__(self) -> None:
        self._conn: Any = None
        self._pump_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._queue: asyncio.Queue[UnitUpdate | None] = asyncio.Queue()
        self._paths: dict[str, str] = {}
        self._units_by_path: dict[str, str] = {}

    # -- connection plumbing -------------------------------------------------

    async def _call(self, message: Any) -> Any:
        """Send one method call and await its reply (errors mapped)."""
        from jeepney import MessageType

        if self._conn is None:
            raise BusConnectionError("bus is not connected")
        serial = next(self._conn.outgoing_serial)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[serial] = future
        try:
            await self._conn.send(message, serial=serial)
            reply = await future
        except BusConnectionError:
            raise
        except Exception as exc:
            raise BusConnectionError(f"bus call failed: {type(exc).__name__}") from exc
        finally:
            self._pending.pop(serial, None)
        if reply.header.message_type == MessageType.error:
            from jeepney import HeaderFields

            error_name = str(
                reply.header.fields.get(HeaderFields.error_name) or "unknown"
            )
            raise _ErrorReply(error_name)
        return reply

    async def _pump(self) -> None:
        """Dispatch replies to waiters and signals to the update queue."""
        from jeepney import HeaderFields, MessageType

        try:
            while True:
                message = await self._conn.receive()
                if message.header.message_type == MessageType.signal:
                    self._dispatch_signal(message)
                    continue
                serial = message.header.fields.get(HeaderFields.reply_serial)
                future = self._pending.pop(serial, None) if serial else None
                if future is not None and not future.done():
                    future.set_result(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(BusConnectionError("bus connection closed"))
            self._pending.clear()
            self._queue.put_nowait(None)

    def _dispatch_signal(self, message: Any) -> None:
        from jeepney import HeaderFields

        interface = message.header.fields.get(HeaderFields.interface)
        member = message.header.fields.get(HeaderFields.member)
        if interface != _PROPERTIES_INTERFACE or member != "PropertiesChanged":
            return
        path = message.header.fields.get(HeaderFields.path)
        unit = self._units_by_path.get(str(path))
        if unit is None:
            return
        body = message.body
        if not isinstance(body, tuple) or len(body) < 3:
            return
        changed_raw = body[1] if isinstance(body[1], dict) else {}
        invalidated_raw = body[2] if isinstance(body[2], (list, tuple)) else ()
        changed = frozenset(str(name) for name in changed_raw) | frozenset(
            str(name) for name in invalidated_raw
        )
        values = {
            str(name): _unwrap_variant(value) for name, value in changed_raw.items()
        }
        self._queue.put_nowait(UnitUpdate(unit=unit, changed=changed, values=values))

    # -- UnitBus protocol ------------------------------------------------------

    async def subscribe(self, units: Sequence[str]) -> None:
        from jeepney import DBusAddress, new_method_call
        from jeepney.io.asyncio import open_dbus_connection

        try:
            self._conn = await open_dbus_connection(bus="SYSTEM")
        except Exception as exc:
            raise BusConnectionError(
                f"system bus connect failed: {type(exc).__name__}"
            ) from exc
        self._pump_task = asyncio.create_task(self._pump())
        manager = DBusAddress(
            _MANAGER_PATH,
            bus_name=_SYSTEMD_BUS_NAME,
            interface="org.freedesktop.systemd1.Manager",
        )
        try:
            await self._call(new_method_call(manager, "Subscribe", "", ()))
            for unit in units:
                try:
                    reply = await self._call(
                        new_method_call(manager, "LoadUnit", "s", (unit,))
                    )
                except _ErrorReply as exc:
                    if exc.error_name == _NO_SUCH_UNIT:
                        continue
                    raise
                path = str(reply.body[0])
                self._paths[unit] = path
                self._units_by_path[path] = unit
                await self._add_match(path)
        except _ErrorReply as exc:
            await self.close()
            if exc.error_name in _PERMISSION_ERRORS:
                raise BusPermissionError(exc.error_name) from exc
            raise BusConnectionError(exc.error_name) from exc
        except BusConnectionError:
            await self.close()
            raise

    async def _add_match(self, path: str) -> None:
        from jeepney import DBusAddress, new_method_call

        rule = (
            "type='signal',"
            f"sender='{_SYSTEMD_BUS_NAME}',"
            f"interface='{_PROPERTIES_INTERFACE}',"
            "member='PropertiesChanged',"
            f"path='{path}'"
        )
        address = DBusAddress(
            "/org/freedesktop/DBus",
            bus_name="org.freedesktop.DBus",
            interface="org.freedesktop.DBus",
        )
        await self._call(new_method_call(address, "AddMatch", "s", (rule,)))

    async def snapshot(self, unit: str) -> UnitSnapshot:
        from jeepney import DBusAddress, new_method_call

        path = self._paths.get(unit)
        if path is None:
            raise UnitNotLoadedError(unit)
        address = DBusAddress(
            path, bus_name=_SYSTEMD_BUS_NAME, interface=_PROPERTIES_INTERFACE
        )
        try:
            reply = await self._call(
                new_method_call(address, "GetAll", "s", (_UNIT_INTERFACE,))
            )
        except _ErrorReply as exc:
            if exc.error_name == _NO_SUCH_UNIT:
                raise UnitNotLoadedError(unit) from exc
            raise BusConnectionError(exc.error_name) from exc
        unit_props = _props_map(reply.body)
        service_props: dict[str, Any] = {}
        try:
            reply = await self._call(
                new_method_call(address, "GetAll", "s", (_SERVICE_INTERFACE,))
            )
            service_props = _props_map(reply.body)
        except _ErrorReply:
            service_props = {}
        return UnitSnapshot(
            unit=unit,
            active_state=str(unit_props.get("ActiveState") or "inactive"),
            sub_state=str(unit_props.get("SubState") or ""),
            invocation_id=_invocation_hex(unit_props.get("InvocationID")),
            unit_type=(
                str(service_props["Type"])
                if isinstance(service_props.get("Type"), str)
                else None
            ),
            result=(
                str(service_props["Result"])
                if isinstance(service_props.get("Result"), str)
                else None
            ),
        )

    async def updates(self) -> AsyncIterator[UnitUpdate]:
        while True:
            item = await self._queue.get()
            if item is None:
                raise BusConnectionError("bus connection closed")
            yield item

    async def close(self) -> None:
        from contextlib import suppress

        if self._pump_task is not None:
            self._pump_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._pump_task
            self._pump_task = None
        if self._conn is not None:
            with suppress(Exception):
                await self._conn.close()
            self._conn = None


__all__ = [
    "SOURCE_URI",
    "TRANSITION_TABLE",
    "UNITS_ENV",
    "BusConnectionError",
    "BusFactory",
    "BusPermissionError",
    "DbusStats",
    "DbusUnitsSource",
    "JeepneyUnitBus",
    "TransitionRow",
    "UnitBus",
    "UnitNotLoadedError",
    "UnitSnapshot",
    "UnitUpdate",
    "classify_transition",
    "dbus_job_event",
    "job_request",
    "map_transition",
    "units_from_env",
]
