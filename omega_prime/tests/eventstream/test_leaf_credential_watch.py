"""Credential watcher tests: metadata-only events, never-read proof.

The never-read proof runs the real inotify backend against a real
credential file while the filesystem layer is instrumented to raise if
the watched path is opened in any reading mode.
"""

from __future__ import annotations

import asyncio
import builtins
import io
import json
import os
import pwd
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from omega_prime.eventstream.envelope import PublishRequest
from omega_prime.eventstream.leaf.credential_watch import (
    CredentialTarget,
    CredentialWatchSource,
    InotifyBackend,
    WatchEvent,
    targets_from_env,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
HOST = "vps-test"


async def _wait_for(predicate: Any, *, timeout: float = 10.0) -> None:
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=timeout)


def _sync_append(appends: list[PublishRequest]) -> Any:
    def append(request: PublishRequest) -> Any:
        appends.append(request)
        return None

    return append


class FakeBackend:
    """Scripted backend: yields its events, then waits for stop."""

    def __init__(self, events: list[WatchEvent]) -> None:
        self._events = events
        self.failed_directories: list[Path] = []
        self.started = 0
        self.closed = 0

    async def start(self) -> None:
        self.started += 1

    async def stream(self, stop: asyncio.Event) -> AsyncIterator[WatchEvent]:
        for event in self._events:
            yield event
        await stop.wait()

    async def aclose(self) -> None:
        self.closed += 1


def _event(target: CredentialTarget, kind: str) -> WatchEvent:
    return WatchEvent(target=target, kind=kind, at=NOW)  # type: ignore[arg-type]


def test_fake_backend_event_mapping(tmp_path: Path) -> None:
    async def scenario() -> None:
        credential = tmp_path / "cred.json"
        credential.write_text("secret", encoding="utf-8")
        target = CredentialTarget(tool="gh", path=credential)
        backend = FakeBackend(
            [
                _event(target, "write_close"),
                _event(target, "replaced"),
                _event(target, "expiry_record"),
                _event(target, "removed"),
            ]
        )
        source = CredentialWatchSource(
            [target],
            backend_factory=lambda _targets: backend,
            host=HOST,
        )
        appends: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(_sync_append(appends), stop))
        await _wait_for(lambda: len(appends) == 4)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)

        types = [r.event.type for r in appends]
        assert types == [
            "omega.auth.session.login_succeeded",
            "omega.auth.session.login_succeeded",
            "omega.auth.session.expired",
            "omega.auth.session.expired",
        ]
        success = appends[0]
        assert success.key == f"{HOST}:gh"
        assert success.topic == "persistent://omega/auth/session"
        data = dict(success.event.data)
        assert data["method"] == "credential-file"
        assert data["actor"] == pwd.getpwuid(os.getuid()).pw_name
        assert data["tool"] == "gh"
        # The raw path never enters the payload.
        assert str(credential) not in json.dumps(data)
        assert dict(appends[2].event.data)["reason"] == "expiry-record"
        assert dict(appends[3].event.data)["reason"] == "credential-removed"
        # Same file version -> same session id for both success events.
        assert (
            dict(appends[0].event.data)["session_id"]
            == dict(appends[1].event.data)["session_id"]
        )
        assert backend.started == 1 and backend.closed == 1

    asyncio.run(scenario())


def test_missing_file_at_event_time_is_counted_not_emitted(tmp_path: Path) -> None:
    async def scenario() -> None:
        target = CredentialTarget(tool="gh", path=tmp_path / "absent.json")
        backend = FakeBackend([_event(target, "write_close")])
        source = CredentialWatchSource(
            [target], backend_factory=lambda _targets: backend, host=HOST
        )
        appends: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(_sync_append(appends), stop))
        await _wait_for(lambda: source.stats.skipped_missing == 1)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        assert appends == []

    asyncio.run(scenario())


def test_append_failure_is_counted_and_the_source_survives(tmp_path: Path) -> None:
    async def scenario() -> None:
        credential = tmp_path / "cred.json"
        credential.write_text("secret", encoding="utf-8")
        target = CredentialTarget(tool="gh", path=credential)
        backend = FakeBackend([_event(target, "write_close")])
        source = CredentialWatchSource(
            [target], backend_factory=lambda _targets: backend, host=HOST
        )
        stop = asyncio.Event()

        def failing_append(request: PublishRequest) -> Any:
            raise RuntimeError("outbox unavailable")

        task = asyncio.create_task(source.run(failing_append, stop))
        await _wait_for(lambda: source.stats.append_errors == 1)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)

    asyncio.run(scenario())


def test_no_targets_runs_inert() -> None:
    async def scenario() -> None:
        source = CredentialWatchSource([], host=HOST)
        appends: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(_sync_append(appends), stop))
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        assert appends == []

    asyncio.run(scenario())


def test_targets_from_env() -> None:
    assert targets_from_env({}) == []
    parsed = targets_from_env(
        {
            "OMEGA_EVENTSTREAM_LEAF_CREDENTIAL_FILES": json.dumps(
                [{"tool": "gh", "path": "/home/x/.config/gh/hosts.yml"}]
            )
        }
    )
    assert parsed == [
        CredentialTarget(tool="gh", path=Path("/home/x/.config/gh/hosts.yml"))
    ]
    with pytest.raises(ValueError):
        targets_from_env({"OMEGA_EVENTSTREAM_LEAF_CREDENTIAL_FILES": "{broken"})
    with pytest.raises(ValueError):
        targets_from_env(
            {"OMEGA_EVENTSTREAM_LEAF_CREDENTIAL_FILES": json.dumps([{"tool": 1}])}
        )


def _install_read_guard(monkeypatch: Any, watched: Path) -> list[Any]:
    """Fail the test if ``watched`` is opened for reading by anyone."""
    hits: list[Any] = []
    real_open = builtins.open
    real_io_open = io.open
    real_os_open = os.open

    def _is_watched(file: Any) -> bool:
        return isinstance(file, (str, Path)) and Path(file) == watched

    def guarded_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if _is_watched(file) and ("r" in mode or "+" in mode):
            hits.append((file, mode))
            raise AssertionError(f"watched credential file opened for read: {mode}")
        return real_open(file, mode, *args, **kwargs)

    def guarded_io_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if _is_watched(file) and ("r" in mode or "+" in mode):
            hits.append((file, mode))
            raise AssertionError(f"watched credential file opened for read: {mode}")
        return real_io_open(file, mode, *args, **kwargs)

    def guarded_os_open(file: Any, flags: int, *args: Any, **kwargs: Any) -> Any:
        if _is_watched(file) and (flags & os.O_ACCMODE) != os.O_WRONLY:
            hits.append((file, flags))
            raise AssertionError("watched credential file opened via os.open")
        return real_os_open(file, flags, *args, **kwargs)

    real_read_bytes = Path.read_bytes
    real_read_text = Path.read_text

    def guarded_read_bytes(self: Path) -> Any:
        if self == watched:
            hits.append((str(self), "path-read"))
            raise AssertionError("watched credential file read via pathlib")
        return real_read_bytes(self)

    def guarded_read_text(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == watched:
            hits.append((str(self), "path-read"))
            raise AssertionError("watched credential file read via pathlib")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_io_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    monkeypatch.setattr(Path, "read_bytes", guarded_read_bytes)
    monkeypatch.setattr(Path, "read_text", guarded_read_text)
    return hits


def test_real_backend_never_reads_and_releases_watches(
    tmp_path: Path, monkeypatch: Any
) -> None:
    async def scenario() -> None:
        credential = tmp_path / "cred.json"
        credential.write_text("top-secret-contents", encoding="utf-8")
        target = CredentialTarget(tool="gh", path=credential)
        # The expiry record exists (empty) before the watch starts, so
        # its creation is not itself an event; only its later
        # write-close signals expiry.
        target.expiry_path.write_text("", encoding="utf-8")
        created: list[InotifyBackend] = []

        def factory(targets: list[CredentialTarget]) -> InotifyBackend:
            backend = InotifyBackend(targets)
            created.append(backend)
            return backend

        source = CredentialWatchSource([target], backend_factory=factory, host=HOST)
        appends: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(_sync_append(appends), stop))
        await _wait_for(lambda: created and created[0].watches_added == 1)

        # Prepare write handles BEFORE the guard: all guarded-window
        # filesystem changes go through pre-opened fds, os.rename and
        # os.unlink, none of which open the watched path for reading.
        replacement = tmp_path / "cred.json.new"
        replacement.write_text("rotated-secret", encoding="utf-8")
        write_fd = os.open(credential, os.O_WRONLY)
        expiry_fd = os.open(target.expiry_path, os.O_WRONLY)
        hits = _install_read_guard(monkeypatch, credential)
        try:
            os.write(write_fd, b"fresh-secret")
            os.close(write_fd)  # IN_CLOSE_WRITE -> login_succeeded
            await _wait_for(lambda: len(appends) == 1)
            os.rename(replacement, credential)  # IN_MOVED_TO -> login_succeeded
            await _wait_for(lambda: len(appends) == 2)
            os.write(expiry_fd, b"expired")
            os.close(expiry_fd)  # expiry record -> expired
            await _wait_for(lambda: len(appends) == 3)
            os.unlink(credential)  # IN_DELETE -> expired (credential-removed)
            await _wait_for(lambda: len(appends) == 4)
            # An attribute touch is ambiguous: it must emit nothing.
            other = tmp_path / "unrelated.txt"
            other.write_text("noise", encoding="utf-8")
            await asyncio.sleep(0.4)
            assert len(appends) == 4
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=10.0)
        assert hits == []
        assert [r.event.type for r in appends] == [
            "omega.auth.session.login_succeeded",
            "omega.auth.session.login_succeeded",
            "omega.auth.session.expired",
            "omega.auth.session.expired",
        ]
        backend = created[0]
        assert backend.watches_added == 1
        assert backend.watches_removed == backend.watches_added

    asyncio.run(scenario())


def test_real_backend_reports_missing_directories(tmp_path: Path) -> None:
    async def scenario() -> None:
        target = CredentialTarget(tool="gh", path=tmp_path / "nope" / "cred.json")
        source = CredentialWatchSource([target], host=HOST)
        appends: list[PublishRequest] = []
        stop = asyncio.Event()
        task = asyncio.create_task(source.run(_sync_append(appends), stop))
        await _wait_for(lambda: source.stats.unwatched_targets == 1)
        stop.set()
        await asyncio.wait_for(task, timeout=10.0)
        assert appends == []

    asyncio.run(scenario())
