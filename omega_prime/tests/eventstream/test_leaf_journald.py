"""Journald follower tests: mapping table, cursor, pressure, restart.

All journal input is synthetic recorded-shape JSON lines; no real host
data and no journalctl subprocess is ever spawned.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from omega_prime.eventstream.envelope import PublishRequest
from omega_prime.eventstream.leaf.journald import (
    MAPPING_TABLE,
    UNMAPPED_TYPES,
    JournaldSource,
    classify_record,
    journalctl_argv,
    map_record,
)
from omega_prime.eventstream.outbox import OutboxFullError
from omega_prime.eventstream.taxonomy import EVENT_TYPES

HOST = "vps-test"
TS = "1767225600000000"  # 2026-01-01T00:00:00Z in journal microseconds


def _line(
    identifier: str,
    message: str,
    *,
    cursor: str = "cursor-1",
    pid: str = "4242",
    host: str | None = HOST,
) -> str:
    record: dict[str, Any] = {
        "SYSLOG_IDENTIFIER": identifier,
        "MESSAGE": message,
        "__CURSOR": cursor,
        "__REALTIME_TIMESTAMP": TS,
        "_PID": pid,
    }
    if host is not None:
        record["_HOSTNAME"] = host
    return json.dumps(record)


ACCEPTED = _line(
    "sshd",
    "Accepted publickey for alice from 203.0.113.7 port 51234 ssh2: "
    "ED25519 SHA256:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    cursor="c-accepted",
)
FAILED = _line(
    "sshd",
    "Failed password for invalid user bob from 203.0.113.8 port 51235 ssh2",
    cursor="c-failed",
)
SESSION_OPENED = _line(
    "sshd",
    "pam_unix(sshd:session): session opened for user alice(uid=1000) "
    "by alice(uid=1000)",
    cursor="c-opened",
)
SESSION_CLOSED = _line(
    "sshd",
    "pam_unix(sshd:session): session closed for user alice",
    cursor="c-closed",
)
DISCONNECTED = _line(
    "sshd",
    "Disconnected from user alice 203.0.113.7 port 51234",
    cursor="c-disconnected",
)
PAM_AUTH_FAILURE = _line(
    "sshd",
    "pam_unix(sshd:auth): authentication failure; logname= uid=0 euid=0 "
    "tty=ssh ruser= rhost=203.0.113.8 user=bob",
    cursor="c-pamfail",
)
SUDO_OPENED = _line(
    "sudo",
    "pam_unix(sudo:session): session opened for user root(uid=0) by alice(uid=1000)",
    cursor="c-sudo-opened",
)
SUDO_OPENED_UID_ONLY = _line(
    "sudo",
    "pam_unix(sudo:session): session opened for user root by (uid=1000)",
    cursor="c-sudo-opened-uid",
)
SUDO_AUTH_FAILURE = _line(
    "sudo",
    "pam_unix(sudo:auth): authentication failure; logname=alice uid=1000 "
    "euid=0 tty=/dev/pts/0 ruser=alice rhost= user=alice",
    cursor="c-sudo-fail",
)
SUDO_CLOSED = _line(
    "sudo",
    "pam_unix(sudo:session): session closed for user root",
    cursor="c-sudo-closed",
)
SUDO_COMMAND = _line(
    "sudo",
    "    alice : PWD=/home/alice ; USER=root ; COMMAND=/bin/ls",
    cursor="c-sudo-command",
)


def _record(line: str) -> dict[str, Any]:
    return dict(json.loads(line))


async def _wait_for(predicate: Any, *, timeout: float = 10.0) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=timeout)


def _run_source(
    source: JournaldSource,
    lines: list[str],
    appends: list[PublishRequest],
    *,
    opened_with: list[str | None] | None = None,
) -> tuple[asyncio.Event, asyncio.Task[None]]:
    stop = asyncio.Event()

    def factory(cursor: str | None) -> AsyncIterator[str]:
        if opened_with is not None:
            opened_with.append(cursor)

        async def stream() -> AsyncIterator[str]:
            for line in lines:
                yield line
            await stop.wait()

        return stream()

    source._stream_factory = factory  # test seam: replace the subprocess

    def sync_append(request: PublishRequest) -> Any:
        appends.append(request)
        return None

    task = asyncio.create_task(source.run(sync_append, stop))
    return stop, task


# --- the mapping table itself ---------------------------------------------


def test_table_covers_every_auth_type_exactly_once() -> None:
    auth_types = {
        name for name in EVENT_TYPES if name.startswith("omega.auth.session.")
    }
    mapped = {
        row.disposition
        for row in MAPPING_TABLE
        if row.disposition.startswith("omega.auth.")
    }
    assert mapped | set(UNMAPPED_TYPES) == auth_types
    assert not mapped & set(UNMAPPED_TYPES)
    for row in MAPPING_TABLE:
        assert row.disposition in auth_types | {"duplicate", "unmapped"}
        assert row.note  # every row carries its reason


def test_each_mapped_row_produces_its_event() -> None:
    cases = [
        (
            ACCEPTED,
            "omega.auth.session.login_succeeded",
            {"actor": "alice", "method": "publickey"},
        ),
        (
            FAILED,
            "omega.auth.session.login_failed",
            {"actor": "bob", "reason": "failed-password"},
        ),
        (
            SESSION_OPENED,
            "omega.auth.session.login_succeeded",
            {"actor": "alice", "method": "pam-session"},
        ),
        (SESSION_CLOSED, "omega.auth.session.logout", {"actor": "alice"}),
        (DISCONNECTED, "omega.auth.session.logout", {"actor": "alice"}),
        (
            SUDO_OPENED,
            "omega.auth.session.login_succeeded",
            {"actor": "alice", "method": "sudo"},
        ),
        (
            SUDO_OPENED_UID_ONLY,
            "omega.auth.session.login_succeeded",
            {"actor": "uid:1000", "method": "sudo"},
        ),
        (
            SUDO_AUTH_FAILURE,
            "omega.auth.session.login_failed",
            {"actor": "alice", "reason": "authentication-failure"},
        ),
    ]
    for line, expected_type, expected_fields in cases:
        mapped = map_record(_record(line))
        assert mapped is not None, line
        event_type, data = mapped
        assert event_type == expected_type
        for key, value in expected_fields.items():
            assert data[key] == value, (line, key)
        assert data["host"] == HOST
        assert data["session_id"].endswith(":4242")


def test_declared_non_mappings_emit_nothing() -> None:
    for line, row_name in (
        (PAM_AUTH_FAILURE, "sshd-pam-auth-failure"),
        (SUDO_CLOSED, "sudo-session-closed"),
        (SUDO_COMMAND, "sudo-command"),
    ):
        classified = classify_record(_record(line))
        assert classified is not None
        row, _match = classified
        assert row.name == row_name
        assert map_record(_record(line)) is None


def test_unmatched_and_foreign_records_are_not_mapped() -> None:
    assert (
        map_record(_record(_line("sshd", "Server listening on 0.0.0.0 port 22.")))
        is None
    )
    assert map_record(_record(_line("cron", "session opened for user root"))) is None
    assert (
        classify_record(_record(_line("sshd", "Connection closed by 203.0.113.9")))
        is None
    )


def test_record_without_host_cannot_map() -> None:
    line = _line(
        "sshd",
        "Accepted publickey for alice from 203.0.113.7 port 51234 ssh2",
        host=None,
    )
    assert classify_record(_record(line)) is not None
    assert map_record(_record(line)) is None


# --- the source ------------------------------------------------------------


def test_source_appends_mapped_events_and_counts_the_rest(tmp_path: Path) -> None:
    async def scenario() -> None:
        source = JournaldSource(state_path=tmp_path / "state.json")
        appends: list[PublishRequest] = []
        lines = [
            ACCEPTED,
            PAM_AUTH_FAILURE,
            SUDO_COMMAND,
            "this is not json",
            _line("sshd", "some unrecognised sshd chatter", cursor="c-noise"),
            SESSION_CLOSED,
        ]
        stop, task = _run_source(source, lines, appends)
        await _wait_for(lambda: len(appends) == 2)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        assert [r.event.type for r in appends] == [
            "omega.auth.session.login_succeeded",
            "omega.auth.session.logout",
        ]
        assert all(r.key == f"{HOST}:sshd" for r in appends)
        assert all(r.topic == "persistent://omega/auth/session" for r in appends)
        stats = source.stats
        assert stats.appended == 2
        assert stats.duplicate_records == 1
        assert stats.unmapped_records == 1
        assert stats.malformed_records == 1
        assert stats.unmatched_records == 1
        state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
        assert state["cursor"] == "c-closed"

    asyncio.run(scenario())


def test_cursor_resume_opens_stream_after_persisted_cursor(tmp_path: Path) -> None:
    async def scenario() -> None:
        state_path = tmp_path / "state.json"
        first = JournaldSource(state_path=state_path)
        appends: list[PublishRequest] = []
        stop, task = _run_source(first, [ACCEPTED], appends)
        await _wait_for(lambda: len(appends) == 1)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)

        opened_with: list[str | None] = []
        second = JournaldSource(state_path=state_path)
        appends2: list[PublishRequest] = []
        stop2, task2 = _run_source(second, [], appends2, opened_with=opened_with)
        await _wait_for(lambda: opened_with)
        stop2.set()
        await asyncio.wait_for(task2, timeout=10.0)
        assert opened_with == ["c-accepted"]

    asyncio.run(scenario())


def test_event_ids_are_deterministic_per_cursor(tmp_path: Path) -> None:
    async def collect(state_path: Path) -> list[str]:
        source = JournaldSource(state_path=state_path)
        appends: list[PublishRequest] = []
        stop, task = _run_source(source, [ACCEPTED, FAILED], appends)
        await _wait_for(lambda: len(appends) == 2)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        return [r.event.id for r in appends]

    async def scenario() -> None:
        first = await collect(tmp_path / "a.json")
        second = await collect(tmp_path / "b.json")
        assert first == second
        assert len(set(first)) == 2

    asyncio.run(scenario())


def test_stream_restart_after_failure_keeps_following(tmp_path: Path) -> None:
    async def scenario() -> None:
        source = JournaldSource(state_path=tmp_path / "state.json")
        appends: list[PublishRequest] = []
        stop = asyncio.Event()
        attempts = 0

        def factory(cursor: str | None) -> AsyncIterator[str]:
            nonlocal attempts
            attempts += 1

            async def stream() -> AsyncIterator[str]:
                if attempts == 1:
                    raise RuntimeError("journal stream died")
                yield ACCEPTED
                await stop.wait()

            return stream()

        source._stream_factory = factory

        def sync_append(request: PublishRequest) -> Any:
            appends.append(request)
            return None

        task = asyncio.create_task(source.run(sync_append, stop))
        await _wait_for(lambda: len(appends) == 1, timeout=15.0)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        assert source.stats.stream_restarts >= 1

    asyncio.run(scenario())


class _PressureStub:
    """Duck-typed outbox seam for pressure tests."""

    def __init__(self) -> None:
        self.pressure_event = asyncio.Event()
        self.pressured = True

    @property
    def is_under_pressure(self) -> bool:
        return self.pressured


def test_pressure_pauses_the_source_until_it_clears(tmp_path: Path) -> None:
    async def scenario() -> None:
        source = JournaldSource(state_path=tmp_path / "state.json")
        stub = _PressureStub()
        source.bind_outbox(stub)  # type: ignore[arg-type]
        appends: list[PublishRequest] = []
        stop, task = _run_source(source, [ACCEPTED], appends)
        await asyncio.sleep(0.3)
        assert appends == []  # paused: nothing appended while pressured
        stub.pressured = False
        await _wait_for(lambda: len(appends) == 1, timeout=15.0)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)

    asyncio.run(scenario())


def test_full_outbox_holds_the_record_and_retries(tmp_path: Path) -> None:
    async def scenario() -> None:
        source = JournaldSource(state_path=tmp_path / "state.json")
        appends: list[PublishRequest] = []
        stop = asyncio.Event()

        def factory(cursor: str | None) -> AsyncIterator[str]:
            async def stream() -> AsyncIterator[str]:
                yield FAILED
                await stop.wait()

            return stream()

        source._stream_factory = factory
        calls = 0

        def flaky_append(request: PublishRequest) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OutboxFullError("outbox capacity exceeded")
            appends.append(request)
            return None

        task = asyncio.create_task(source.run(flaky_append, stop))
        await _wait_for(lambda: len(appends) == 1, timeout=15.0)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        assert calls == 2  # held and retried, never dropped
        assert source.stats.appended == 1

    asyncio.run(scenario())


def test_event_time_comes_from_the_record(tmp_path: Path) -> None:
    async def scenario() -> None:
        source = JournaldSource(state_path=tmp_path / "state.json")
        appends: list[PublishRequest] = []
        stop, task = _run_source(source, [ACCEPTED], appends)
        await _wait_for(lambda: len(appends) == 1)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        assert appends[0].event.time == datetime(2026, 1, 1, tzinfo=UTC)

    asyncio.run(scenario())


def test_journalctl_argv_shape() -> None:
    assert journalctl_argv(None) == [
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
    assert journalctl_argv("cur123")[-2:] == ["--after-cursor", "cur123"]
