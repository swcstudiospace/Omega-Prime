"""Journal login follower: sshd/sudo journal records -> omega.auth.session.*.

The follower consumes a ``journalctl -f -o json`` stream (the subprocess
is injected, so tests never spawn journalctl) filtered to the sshd and
sudo identifiers, and maps records to auth events by the explicit table
below. The table is the contract: every row names its disposition, and
the tests assert the table entry by entry.

Mapped rows (journal shape -> event):

- ``sshd-accepted``: sshd ``Accepted <method> for <user> from ...`` ->
  ``login_succeeded`` (method = the accepted authentication method).
- ``sshd-failed``: sshd ``Failed <method> for [invalid user] <user> from
  ...`` -> ``login_failed`` (reason ``failed-<method>``).
- ``sshd-session-opened``: ``pam_unix(sshd:session): session opened for
  user <user>`` -> ``login_succeeded`` (method ``pam-session``). A real
  login produces both this record and ``sshd-accepted``; both are
  emitted, because each is a distinct journal observation and the
  taxonomy has no deduplication concept at the producer.
- ``sshd-session-closed``: ``pam_unix(sshd:session): session closed for
  user <user>`` -> ``logout``.
- ``sudo-session-opened``: ``pam_unix(sudo:session): session opened for
  user <target> by <actor>(uid=N)`` -> ``login_succeeded`` with tool
  ``sudo`` (method ``sudo``); the actor is the invoking user named in
  the record, falling back to ``uid:<n>`` when only the uid is given.
- ``sudo-auth-failure``: ``pam_unix(sudo:auth): authentication failure;
  ... user=<user>`` -> ``login_failed`` with tool ``sudo``.

Declared non-mappings (counted and skipped, never synthesized):

- ``sshd-pam-auth-failure`` (duplicate): the PAM ``sshd:auth``
  authentication-failure record duplicates the evidence of
  ``sshd-failed`` for the same attempt; emitting both would report one
  failure twice.
- ``sshd-disconnected-user`` (duplicate): ``Disconnected from user
  <user> ...`` accompanies the PAM session close for the same
  disconnect; ``sshd-session-closed`` is the canonical logout evidence,
  so the disconnect record is counted, not emitted.
- ``sudo-session-closed`` (unmapped): the record names no actor, and
  the auth payload requires one; a sudo session close is not guessed
  into a logout.
- ``sudo-command`` (unmapped): a sudo command line evidences command
  execution, not an authentication; ``sudo-session-opened`` is the
  authentication evidence for sudo.

Taxonomy types this source never emits, with reasons:

- ``omega.auth.session.login_started``: at sshd's default LogLevel
  (INFO) the journal records authentication outcomes and PAM session
  open/close, but no distinct pre-authentication attempt record;
  connection banners are logged only at VERBOSE. There is no honest
  journal shape to map from.
- ``omega.auth.session.expired``: journal session records evidence an
  explicit close (mapped to ``logout``), never an expiry. Expiry is
  evidenced by the credential watcher (credential_watch.py).

Identity and delivery:

- Payload identity comes from journal fields only: host from
  ``_HOSTNAME``, the actor from the record's message shape, the tool
  from ``SYSLOG_IDENTIFIER``. Records missing a usable host are
  counted as malformed and skipped, never guessed.
- ``session_id`` is ``<tool>:<_PID>`` — the journal process instance
  that handled the connection — falling back to a hash of the record
  cursor when ``_PID`` is absent.
- The journal cursor is persisted next to the outbox (same state
  directory) after every processed record. Event ids are derived
  deterministically from the cursor, so a crash between append and
  cursor persist replays the record under the same event id and the
  downstream (subscription, ce_id) idempotency ledger absorbs it.
- Backpressure: appends go through the outbox's byte limits. While the
  outbox reports pressure (the 105-02 ``pressure_event`` seam, bound by
  the daemon), the follower stops pulling the stream — the journal
  itself is the buffer, and the cursor means nothing is lost. A hard
  ``OutboxFullError`` holds the current record and retries it after a
  bounded backoff wait; a record whose append fails for any other
  reason is counted and skipped (its cursor still advances, so one
  poison record cannot wedge the feed). Nothing is dropped silently:
  every skip lands on :attr:`JournaldSource.stats`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from omega_prime.eventstream.backoff import decorrelated_jitter
from omega_prime.eventstream.envelope import CloudEvent, PublishRequest
from omega_prime.eventstream.leaf import LEAF_PRODUCER_NAME
from omega_prime.eventstream.outbox import OutboxFullError, SQLiteOutbox
from omega_prime.eventstream.taxonomy import get_event_type, schema_uri_for_type

SOURCE_URI = "urn:omega:eventstream:leaf-journald"
JOURNALD_IDENTIFIERS = ("sshd", "sudo")
STATE_FILENAME = "leaf-journald-state.json"

#: Callable that opens a journal line stream after ``cursor`` (None = live tail).
StreamFactory = Callable[[str | None], AsyncIterator[str]]
Clock = Callable[[], datetime]
AppendFn = Callable[[PublishRequest], Any]


def auth_event(
    event_type: str,
    data: dict[str, str],
    *,
    key: str,
    event_id: str,
    source_uri: str,
    now: datetime,
) -> CloudEvent:
    """Build one taxonomy-valid omega.auth.session.* CloudEvent."""
    return CloudEvent.model_validate(
        {
            "specversion": "1.0",
            "id": event_id,
            "source": source_uri,
            "type": event_type,
            "subject": data["session_id"],
            "time": now,
            "datacontenttype": "application/json",
            "dataschema": schema_uri_for_type(event_type),
            "data": data,
            "omegakey": key,
        }
    )


def auth_request(
    event_type: str,
    data: dict[str, str],
    *,
    event_id: str,
    source_uri: str,
    now: datetime,
) -> PublishRequest:
    """Build the PublishRequest for one auth event (key = host:tool)."""
    key = f"{data['host']}:{data['tool']}"
    event = auth_event(
        event_type,
        data,
        key=key,
        event_id=event_id,
        source_uri=source_uri,
        now=now,
    )
    return PublishRequest(
        event=event,
        topic=get_event_type(event_type).topic,
        key=key,
        sequence_id=0,
        producer_name=LEAF_PRODUCER_NAME,
    )


@dataclass(frozen=True)
class MappingRow:
    """One row of the journal -> taxonomy mapping table."""

    name: str
    identifier: str
    pattern: re.Pattern[str]
    disposition: str  # an event type, "duplicate", or "unmapped"
    note: str


MAPPING_TABLE: tuple[MappingRow, ...] = (
    MappingRow(
        name="sshd-accepted",
        identifier="sshd",
        pattern=re.compile(
            r"^Accepted (?P<method>\S+) for (?P<user>\S+) from \S+ port \d+"
        ),
        disposition="omega.auth.session.login_succeeded",
        note="sshd's own record of a successful authentication.",
    ),
    MappingRow(
        name="sshd-failed",
        identifier="sshd",
        pattern=re.compile(
            r"^Failed (?P<method>\S+) for (?:invalid user )?(?P<user>\S+)"
            r" from \S+ port \d+"
        ),
        disposition="omega.auth.session.login_failed",
        note="sshd's own record of a failed authentication attempt.",
    ),
    MappingRow(
        name="sshd-session-opened",
        identifier="sshd",
        pattern=re.compile(
            r"^pam_unix\(sshd:session\): session opened for user"
            r" (?P<user>[^\s(]+)(?:\(uid=\d+\))?"
        ),
        disposition="omega.auth.session.login_succeeded",
        note="PAM session open; distinct observation from sshd-accepted.",
    ),
    MappingRow(
        name="sshd-session-closed",
        identifier="sshd",
        pattern=re.compile(
            r"^pam_unix\(sshd:session\): session closed for user (?P<user>\S+)"
        ),
        disposition="omega.auth.session.logout",
        note="PAM session close is the journal's logout evidence.",
    ),
    MappingRow(
        name="sshd-disconnected-user",
        identifier="sshd",
        pattern=re.compile(r"^Disconnected from user (?P<user>\S+) \S+ port \d+"),
        disposition="duplicate",
        note="Accompanies sshd-session-closed for the same disconnect.",
    ),
    MappingRow(
        name="sshd-pam-auth-failure",
        identifier="sshd",
        pattern=re.compile(r"^pam_unix\(sshd:auth\): authentication failure;"),
        disposition="duplicate",
        note="Duplicates sshd-failed for the same attempt; counted, not emitted.",
    ),
    MappingRow(
        name="sudo-session-opened",
        identifier="sudo",
        pattern=re.compile(
            r"^pam_unix\(sudo:session\): session opened for user"
            r" (?P<target>[^\s(]+)(?:\(uid=\d+\))?"
            r" by (?:(?P<actor>[^\s(]+) *)?\(uid=(?P<uid>\d+)\)"
        ),
        disposition="omega.auth.session.login_succeeded",
        note="A sudo session opens only after sudo authentication succeeds.",
    ),
    MappingRow(
        name="sudo-auth-failure",
        identifier="sudo",
        pattern=re.compile(
            r"^pam_unix\(sudo:auth\): authentication failure;.*\buser=(?P<user>\S+)"
        ),
        disposition="omega.auth.session.login_failed",
        note="PAM records the sudo authentication failure and its user.",
    ),
    MappingRow(
        name="sudo-session-closed",
        identifier="sudo",
        pattern=re.compile(r"^pam_unix\(sudo:session\): session closed for user \S+"),
        disposition="unmapped",
        note="The record names no actor; the auth payload requires one.",
    ),
    MappingRow(
        name="sudo-command",
        identifier="sudo",
        pattern=re.compile(r"^\s*\S+ : .*; COMMAND="),
        disposition="unmapped",
        note="Command execution is not an authentication event.",
    ),
)

#: Auth taxonomy types this source never emits, and why (see module docstring).
UNMAPPED_TYPES: dict[str, str] = {
    "omega.auth.session.login_started": (
        "no distinct pre-authentication record exists in the journal at "
        "sshd's default log level"
    ),
    "omega.auth.session.expired": (
        "journal session records evidence an explicit close (logout), "
        "never an expiry; expiry is the credential watcher's evidence"
    ),
}


@dataclass
class JournalStats:
    """Counters for everything the follower saw and what it did with it."""

    appended: int = 0
    by_type: dict[str, int] = field(default_factory=dict)
    duplicate_records: int = 0
    unmapped_records: int = 0
    unmatched_records: int = 0
    malformed_records: int = 0
    append_errors: int = 0
    dropped_on_stop: int = 0
    stream_restarts: int = 0


def _event_id_for_cursor(cursor: str) -> str:
    return hashlib.sha256(f"journald:{cursor}".encode()).hexdigest()


def _record_time(record: dict[str, Any], clock: Clock) -> datetime:
    raw = record.get("__REALTIME_TIMESTAMP")
    if isinstance(raw, str) and raw.isdigit():
        return datetime.fromtimestamp(int(raw) / 1_000_000, tz=UTC)
    return clock()


def _session_id(record: dict[str, Any], tool: str, cursor: str) -> str:
    pid = record.get("_PID")
    if isinstance(pid, str) and pid.isdigit():
        return f"{tool}:{pid}"
    digest = hashlib.sha256(f"session:{cursor}".encode()).hexdigest()
    return f"{tool}:{digest[:16]}"


def classify_record(
    record: dict[str, Any],
) -> tuple[MappingRow, re.Match[str]] | None:
    """Return the table row (and match) that claims this record, if any."""
    identifier = record.get("SYSLOG_IDENTIFIER")
    message = record.get("MESSAGE")
    if identifier not in JOURNALD_IDENTIFIERS or not isinstance(message, str):
        return None
    for row in MAPPING_TABLE:
        if row.identifier != identifier:
            continue
        match = row.pattern.search(message)
        if match is not None:
            return row, match
    return None


def map_record(record: dict[str, Any]) -> tuple[str, dict[str, str]] | None:
    """Map one journal record to (event type, payload) by the table.

    Returns None for duplicate/unmapped rows, for records no row claims,
    and for claimed records whose payload identity is unusable (no host).
    """
    classified = classify_record(record)
    if classified is None:
        return None
    row, match = classified
    if row.disposition in {"duplicate", "unmapped"}:
        return None
    host = record.get("_HOSTNAME")
    if not isinstance(host, str) or not host.strip():
        return None
    tool = row.identifier
    cursor = str(record.get("__CURSOR") or "")
    base = {
        "host": host,
        "tool": tool,
        "session_id": _session_id(record, tool, cursor),
    }
    groups = match.groupdict()
    if row.name == "sshd-accepted":
        data = {
            **base,
            "actor": groups["user"],
            "action": "login",
            "method": groups["method"],
        }
    elif row.name == "sshd-failed":
        data = {
            **base,
            "actor": groups["user"],
            "action": "login",
            "reason": f"failed-{groups['method']}",
        }
    elif row.name == "sshd-session-opened":
        data = {
            **base,
            "actor": groups["user"],
            "action": "login",
            "method": "pam-session",
        }
    elif row.name == "sshd-session-closed":
        data = {**base, "actor": groups["user"], "action": "logout"}
    elif row.name == "sudo-session-opened":
        actor = groups.get("actor") or f"uid:{groups['uid']}"
        data = {**base, "actor": actor, "action": "login", "method": "sudo"}
    elif row.name == "sudo-auth-failure":
        data = {
            **base,
            "actor": groups["user"],
            "action": "login",
            "reason": "authentication-failure",
        }
    else:  # pragma: no cover - the table and the builders move together
        return None
    return row.disposition, data


def default_state_path() -> Path:
    """Cursor state file: beside the outbox, per the leaf's env contract."""
    outbox = os.environ.get("OMEGA_EVENTSTREAM_LEAF_OUTBOX")
    if outbox:
        return Path(outbox).expanduser().with_name(STATE_FILENAME)
    return Path.home() / ".omega-prime" / STATE_FILENAME


def journalctl_argv(cursor: str | None) -> list[str]:
    """The follower's journalctl invocation (filtered, JSON, following)."""
    argv = [
        "journalctl",
        "-f",
        "-o",
        "json",
        "--no-pager",
        "-t",
        "sshd",
        "-t",
        "sudo",
    ]
    if cursor:
        argv += ["--after-cursor", cursor]
    return argv


async def _journalctl_stream(cursor: str | None) -> AsyncIterator[str]:
    """Yield journal lines from a real journalctl subprocess."""
    process = await asyncio.create_subprocess_exec(
        *journalctl_argv(cursor),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        assert process.stdout is not None
        async for raw in process.stdout:
            yield raw.decode("utf-8", errors="replace")
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5.0)
            except TimeoutError:
                process.kill()
                await process.wait()


async def _wait_or_stop(stop: asyncio.Event, delay: float) -> bool:
    """Wait ``delay`` (a bounded backoff) or until stop; True if stopped."""
    if stop.is_set():
        return True
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay)
    except TimeoutError:
        return False
    return True


class JournaldSource:
    """Push-stream source: journal logins -> outbox auth events."""

    name = "journald"

    def __init__(
        self,
        *,
        stream_factory: StreamFactory | None = None,
        state_path: Path | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._stream_factory = stream_factory or _journalctl_stream
        self._state_path = (
            state_path if state_path is not None else default_state_path()
        )
        self._clock = clock or (lambda: datetime.now(UTC))
        self.stats = JournalStats()
        self._pressure_event: asyncio.Event | None = None
        self._is_pressured: Callable[[], bool] | None = None

    def bind_outbox(self, outbox: SQLiteOutbox) -> None:
        """Bind the outbox pressure seam (called by the daemon at startup)."""
        self._pressure_event = outbox.pressure_event
        self._is_pressured = lambda: outbox.is_under_pressure

    def _load_cursor(self) -> str | None:
        try:
            payload = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        cursor = payload.get("cursor") if isinstance(payload, dict) else None
        return cursor if isinstance(cursor, str) and cursor else None

    def _persist_cursor(self, cursor: str) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"cursor": cursor}), encoding="utf-8")
        os.replace(tmp, self._state_path)

    async def _wait_out_pressure(self, stop: asyncio.Event) -> None:
        """Pause while the outbox is under pressure; the journal buffers."""
        delay = 1.0
        while (
            self._is_pressured is not None
            and self._is_pressured()
            and not stop.is_set()
        ):
            if await _wait_or_stop(stop, delay):
                return
            delay = decorrelated_jitter(delay)

    async def _append_record(
        self, append: AppendFn, request: PublishRequest, stop: asyncio.Event
    ) -> str:
        """Append one request: 'appended', 'stopped', or 'failed'.

        A full outbox holds the record and retries after bounded backoff
        waits — the record is never dropped for fullness. Any other
        append failure is terminal for the record ('failed').
        """
        delay = 1.0
        while True:
            await self._wait_out_pressure(stop)
            if stop.is_set():
                return "stopped"
            try:
                append(request)
                return "appended"
            except OutboxFullError:
                if await _wait_or_stop(stop, delay):
                    return "stopped"
                delay = decorrelated_jitter(delay)
            except Exception:
                return "failed"

    def _classify(self, line: str) -> tuple[str | None, PublishRequest | None]:
        """Parse and map one line; returns (cursor, request-or-None)."""
        try:
            record = json.loads(line)
        except ValueError:
            self.stats.malformed_records += 1
            return None, None
        if not isinstance(record, dict):
            self.stats.malformed_records += 1
            return None, None
        raw_cursor = record.get("__CURSOR")
        cursor = raw_cursor if isinstance(raw_cursor, str) and raw_cursor else None
        classified = classify_record(record)
        if classified is None:
            if record.get("SYSLOG_IDENTIFIER") in JOURNALD_IDENTIFIERS:
                self.stats.unmatched_records += 1
            return cursor, None
        row, _match = classified
        if row.disposition == "duplicate":
            self.stats.duplicate_records += 1
            return cursor, None
        if row.disposition == "unmapped":
            self.stats.unmapped_records += 1
            return cursor, None
        mapped = map_record(record)
        if mapped is None:
            self.stats.malformed_records += 1
            return cursor, None
        event_type, data = mapped
        try:
            request = auth_request(
                event_type,
                data,
                event_id=_event_id_for_cursor(cursor or line.strip()),
                source_uri=SOURCE_URI,
                now=_record_time(record, self._clock),
            )
        except Exception:
            # A payload the taxonomy rejects is a mapping bug's symptom,
            # not a stream failure: count it and let the cursor advance
            # so one bad record cannot wedge the feed.
            self.stats.malformed_records += 1
            return cursor, None
        return cursor, request

    async def run(self, append: AppendFn, stop: asyncio.Event) -> None:
        cursor = self._load_cursor()
        delay = 1.0
        while not stop.is_set():
            stream = self._stream_factory(cursor)
            produced = False
            try:
                async for line in stream:
                    if stop.is_set():
                        break
                    produced = True
                    record_cursor, request = self._classify(line)
                    if request is not None:
                        outcome = await self._append_record(append, request, stop)
                        if outcome == "appended":
                            self.stats.appended += 1
                            self.stats.by_type[request.event.type] = (
                                self.stats.by_type.get(request.event.type, 0) + 1
                            )
                        elif outcome == "failed":
                            self.stats.append_errors += 1
                        else:
                            self.stats.dropped_on_stop += 1
                            return
                    if record_cursor:
                        self._persist_cursor(record_cursor)
                        cursor = record_cursor
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # a dead stream is a restart, counted below
            finally:
                aclose = getattr(stream, "aclose", None)
                if callable(aclose):
                    await aclose()
            if stop.is_set():
                break
            self.stats.stream_restarts += 1
            if produced:
                delay = 1.0
            if await _wait_or_stop(stop, delay):
                break
            delay = decorrelated_jitter(delay)
