"""Credential-file metadata watcher: tool logins -> omega.auth.session.*.

The watcher observes a configured list of credential files (Claude Code,
gh, railway CLI credential stores and the like) through inotify on their
parent directories and turns *metadata* changes into auth events:

- a completed write-close or an atomic replace (move-in) of a credential
  file -> ``login_succeeded`` (method ``credential-file``): a login tool
  finished storing fresh credentials.
- removal of a credential file -> ``expired`` (reason
  ``credential-removed``).
- appearance of the operator-declared expiry record (the sibling file
  ``<credential file name>.expired``) -> ``expired`` (reason
  ``expiry-record``).
- anything else (attribute touches, partial writes, unrelated names)
  emits nothing: ambiguous changes are not guessed into events.

Contents are never read. The implementation opens no credential file in
any mode: inotify needs only the parent directory path, and the single
``stat`` per emitted event reads metadata (owner, inode, mtime) — the
owner names the actor, the inode+mtime pair identifies the credential
version as the session id. The test suite instruments the filesystem
layer and fails if any watched path is opened for reading or hashed.

Only metadata enters the payload: the configured tool label (never the
raw path), the file owner's name as actor, the event time, and the
change kind carried by the taxonomy's method/reason fields.

Configuration is deployment data, not code: the daemon's factory reads
``OMEGA_EVENTSTREAM_LEAF_CREDENTIAL_FILES``, a JSON list of
``{"tool": ..., "path": ...}`` objects. Real paths on the VPS live in
the leaf's env file; the repo carries names only. A configured directory
that does not exist when the source starts is counted on
:attr:`CredentialWatchSource.stats` as unwatched and skipped (the rest
of the leaf keeps running); restart the leaf after creating it.

Watch lifecycle: the source owns its backend. Every backend session
adds one watch per watched directory at start and removes every watch
on close; the tests assert add/remove symmetry, including across the
source's restart-on-backend-failure loop (bounded backoff waits, the
only waiting this module does — there is no polling anywhere: inotify
callbacks push events into a queue the source drains).
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import hashlib
import json
import os
import pwd
import socket
import struct
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from omega_prime.eventstream.backoff import decorrelated_jitter
from omega_prime.eventstream.envelope import PublishRequest
from omega_prime.eventstream.leaf.journald import auth_request

SOURCE_URI = "urn:omega:eventstream:leaf-credential-watch"
CREDENTIAL_FILES_ENV = "OMEGA_EVENTSTREAM_LEAF_CREDENTIAL_FILES"
EXPIRY_RECORD_SUFFIX = ".expired"

WatchKind = Literal["write_close", "replaced", "removed", "expiry_record"]
Clock = Callable[[], datetime]
AppendFn = Callable[[PublishRequest], Any]


@dataclass(frozen=True)
class CredentialTarget:
    """One watched credential file and the tool label it publishes as."""

    tool: str
    path: Path
    expiry_record: Path | None = None

    @property
    def expiry_path(self) -> Path:
        if self.expiry_record is not None:
            return self.expiry_record
        return Path(f"{self.path}{EXPIRY_RECORD_SUFFIX}")


@dataclass(frozen=True)
class WatchEvent:
    """One translated filesystem observation about a credential target."""

    target: CredentialTarget
    kind: WatchKind
    at: datetime


@dataclass
class CredentialStats:
    """Counters for everything the watcher saw and did."""

    appended: int = 0
    by_type: dict[str, int] = field(default_factory=dict)
    skipped_missing: int = 0
    append_errors: int = 0
    backend_restarts: int = 0
    unwatched_targets: int = 0


def targets_from_env(
    environ: Mapping[str, str] | None = None,
) -> list[CredentialTarget]:
    """Parse the deployment's credential watch list (JSON in the env).

    Absent/empty means the source runs inert. Malformed content raises:
    an operator configuration error should be loud at daemon startup,
    not a silently unwatched credential file.
    """
    env = os.environ if environ is None else environ
    raw = env.get(CREDENTIAL_FILES_ENV)
    if not raw:
        return []
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise ValueError(f"{CREDENTIAL_FILES_ENV} must be a JSON list")
    targets: list[CredentialTarget] = []
    for entry in parsed:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("tool"), str)
            or not isinstance(entry.get("path"), str)
        ):
            raise ValueError(
                f"{CREDENTIAL_FILES_ENV} entries must be "
                '{"tool": str, "path": str} objects'
            )
        targets.append(CredentialTarget(tool=entry["tool"], path=Path(entry["path"])))
    return targets


# --- inotify backend -------------------------------------------------------

_IN_CLOSE_WRITE = 0x0000_0008
_IN_MOVED_FROM = 0x0000_0040
_IN_MOVED_TO = 0x0000_0080
_IN_CREATE = 0x0000_0100
_IN_DELETE = 0x0000_0200
_IN_Q_OVERFLOW = 0x0000_4000
_WATCH_MASK = _IN_CLOSE_WRITE | _IN_MOVED_FROM | _IN_MOVED_TO | _IN_CREATE | _IN_DELETE
_IN_NONBLOCK = 0o000_4000
_IN_CLOEXEC = 0o200_0000
_EVENT_HEADER = struct.Struct("iIII")


class InotifyBackend:
    """Real inotify backend (libc via ctypes; no third-party dependency).

    Watches the parent directories of the configured targets — a
    directory watch survives atomic replaces of the file itself, which
    a file watch would not. Adds watches in :meth:`start`, removes
    every one in :meth:`aclose`.
    """

    def __init__(
        self, targets: list[CredentialTarget], *, clock: Clock | None = None
    ) -> None:
        self._targets = targets
        self._clock = clock or (lambda: datetime.now(UTC))
        self._queue: asyncio.Queue[WatchEvent] = asyncio.Queue()
        self._fd: int | None = None
        self._watches: dict[int, Path] = {}
        self.watches_added = 0
        self.watches_removed = 0
        self.failed_directories: list[Path] = []

    def _libc(self) -> Any:
        library = ctypes.util.find_library("c")
        return ctypes.CDLL(library, use_errno=True)

    async def start(self) -> None:
        libc = self._libc()
        fd = int(libc.inotify_init1(_IN_NONBLOCK | _IN_CLOEXEC))
        if fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 failed")
        self._fd = fd
        directories = sorted({target.path.parent for target in self._targets})
        for directory in directories:
            wd = int(libc.inotify_add_watch(fd, os.fsencode(directory), _WATCH_MASK))
            if wd < 0:
                self.failed_directories.append(directory)
                continue
            self._watches[wd] = directory
            self.watches_added += 1
        loop = asyncio.get_running_loop()
        loop.add_reader(fd, self._on_readable)

    def _on_readable(self) -> None:
        if self._fd is None:
            return
        while True:
            try:
                chunk = os.read(self._fd, 65536)
            except BlockingIOError:
                return
            except OSError:
                return
            if not chunk:
                return
            self._translate(chunk)

    def _translate(self, chunk: bytes) -> None:
        offset = 0
        while offset + _EVENT_HEADER.size <= len(chunk):
            wd, mask, _cookie, name_len = _EVENT_HEADER.unpack_from(chunk, offset)
            offset += _EVENT_HEADER.size
            raw_name = chunk[offset : offset + name_len]
            offset += name_len
            if mask & _IN_Q_OVERFLOW:
                continue
            directory = self._watches.get(wd)
            if directory is None:
                continue
            name = os.fsdecode(raw_name.split(b"\0", 1)[0])
            for target in self._targets:
                if target.path.parent != directory:
                    continue
                kind = self._classify(target, name, mask)
                if kind is not None:
                    self._queue.put_nowait(
                        WatchEvent(target=target, kind=kind, at=self._clock())
                    )

    @staticmethod
    def _classify(target: CredentialTarget, name: str, mask: int) -> WatchKind | None:
        if name == target.expiry_path.name:
            if mask & (_IN_CLOSE_WRITE | _IN_MOVED_TO | _IN_CREATE):
                return "expiry_record"
            return None
        if name != target.path.name:
            return None
        if mask & _IN_CLOSE_WRITE:
            return "write_close"
        if mask & _IN_MOVED_TO:
            return "replaced"
        if mask & (_IN_DELETE | _IN_MOVED_FROM):
            return "removed"
        return None

    async def stream(self, stop: asyncio.Event) -> AsyncIterator[WatchEvent]:
        stop_task = asyncio.ensure_future(stop.wait())
        try:
            while not stop.is_set():
                get_task = asyncio.ensure_future(self._queue.get())
                done, _pending = await asyncio.wait(
                    {get_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if stop_task in done or stop.is_set():
                    get_task.cancel()
                    return
                yield get_task.result()
        finally:
            stop_task.cancel()

    async def aclose(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        loop = asyncio.get_running_loop()
        loop.remove_reader(fd)
        libc = self._libc()
        for wd in list(self._watches):
            if int(libc.inotify_rm_watch(fd, wd)) == 0:
                self.watches_removed += 1
            del self._watches[wd]
        os.close(fd)


class WatchBackendFactory:
    """Builds a fresh backend per session (the source's restart seam)."""

    def __call__(self, targets: list[CredentialTarget]) -> InotifyBackend:
        return InotifyBackend(targets)


BackendFactory = Callable[[list[CredentialTarget]], Any]


def _owner_name(stat_result: os.stat_result) -> str:
    """The file owner's name from a stat result (metadata only)."""
    try:
        return pwd.getpwuid(stat_result.st_uid).pw_name
    except (KeyError, OverflowError):
        return f"uid:{stat_result.st_uid}"


class CredentialWatchSource:
    """Push-stream source: credential metadata -> outbox auth events."""

    name = "credential-watch"

    def __init__(
        self,
        targets: list[CredentialTarget],
        *,
        backend_factory: BackendFactory | None = None,
        host: str | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._targets = list(targets)
        self._backend_factory = backend_factory or WatchBackendFactory()
        self._host = host or socket.gethostname()
        self._clock = clock or (lambda: datetime.now(UTC))
        self.stats = CredentialStats()

    @classmethod
    def from_environment(cls) -> CredentialWatchSource:
        return cls(targets_from_env())

    def _handle(self, event: WatchEvent, append: AppendFn) -> None:
        target = event.target
        if event.kind in {"write_close", "replaced"}:
            try:
                stat_result = os.stat(target.path)
            except OSError:
                self.stats.skipped_missing += 1
                return
            actor = _owner_name(stat_result)
            session_id = hashlib.sha256(
                f"{target.tool}:{stat_result.st_ino}:{stat_result.st_mtime_ns}".encode()
            ).hexdigest()
            event_id = hashlib.sha256(
                f"credential-watch:{session_id}:{event.kind}".encode()
            ).hexdigest()
            data = {
                "host": self._host,
                "tool": target.tool,
                "session_id": session_id,
                "actor": actor,
                "action": "login",
                "method": "credential-file",
            }
            event_type = "omega.auth.session.login_succeeded"
        else:
            reason = (
                "credential-removed" if event.kind == "removed" else "expiry-record"
            )
            session_id = hashlib.sha256(
                f"{target.tool}:{target.path}:expired:{event.at.isoformat()}".encode()
            ).hexdigest()
            event_id = hashlib.sha256(
                f"credential-watch:{session_id}:{event.kind}".encode()
            ).hexdigest()
            try:
                actor = _owner_name(os.stat(target.path.parent))
            except OSError:
                actor = "unknown"
            data = {
                "host": self._host,
                "tool": target.tool,
                "session_id": session_id,
                "actor": actor,
                "action": "expired",
                "reason": reason,
            }
            event_type = "omega.auth.session.expired"
        try:
            request = auth_request(
                event_type,
                data,
                event_id=event_id,
                source_uri=SOURCE_URI,
                now=event.at,
            )
            append(request)
        except Exception:
            self.stats.append_errors += 1
            return
        self.stats.appended += 1
        self.stats.by_type[event_type] = self.stats.by_type.get(event_type, 0) + 1

    async def run(self, append: AppendFn, stop: asyncio.Event) -> None:
        if not self._targets:
            await stop.wait()
            return
        delay = 1.0
        while not stop.is_set():
            backend = self._backend_factory(self._targets)
            try:
                await backend.start()
                self.stats.unwatched_targets += len(
                    getattr(backend, "failed_directories", [])
                )
                async for event in backend.stream(stop):
                    if stop.is_set():
                        break
                    self._handle(event, append)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # a dead backend is a restart, counted below
            finally:
                await backend.aclose()
            if stop.is_set():
                break
            self.stats.backend_restarts += 1
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
                break
            except TimeoutError:
                pass
            delay = decorrelated_jitter(delay)
