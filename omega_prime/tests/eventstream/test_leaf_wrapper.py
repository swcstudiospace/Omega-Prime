"""Leaf job-wrapper tests: event sequence, exit codes, metadata-only data."""

from __future__ import annotations

import io
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from omega_prime.eventstream.config import EventStreamConfig
from omega_prime.eventstream.leaf import LEAF_PRODUCER_NAME
from omega_prime.eventstream.leaf.wrapper import run_wrapped_job
from omega_prime.eventstream.outbox import SQLiteOutbox


def _outbox(tmp_path: Path) -> SQLiteOutbox:
    return SQLiteOutbox(
        tmp_path / "leaf-outbox.sqlite3",
        producer_name=LEAF_PRODUCER_NAME,
        config=EventStreamConfig(),
    )


def _stored_events(outbox: SQLiteOutbox) -> list[dict[str, Any]]:
    import asyncio

    async def collect() -> list[dict[str, Any]]:
        records = await outbox.pending()
        return [
            {
                "type": record.event.type,
                "key": record.key,
                "data": dict(record.event.data),
                "bytes": record.event.to_bytes(),
            }
            for record in records
        ]

    return asyncio.run(collect())


def _runner(exit_code: int, calls: list[Sequence[str]]) -> Any:
    def run(argv: Sequence[str]) -> int:
        calls.append(argv)
        return exit_code

    return run


def test_success_sequence_and_exit_code(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    calls: list[Sequence[str]] = []
    result = run_wrapped_job(
        ["/usr/bin/true"],
        outbox=outbox,
        job_id="job-1",
        runner=_runner(0, calls),
        stderr=io.StringIO(),
    )
    assert result == 0
    assert calls == [["/usr/bin/true"]]
    events = _stored_events(outbox)
    assert [event["type"] for event in events] == [
        "omega.job.queued",
        "omega.job.started",
        "omega.job.succeeded",
    ]
    assert all(event["key"] == "job-1" for event in events)
    assert events[0]["data"]["queue"] == "true"
    assert events[2]["data"]["result_ref"] == "exit-code:0"


def test_failure_and_signal_terminal_events(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    result = run_wrapped_job(
        ["make"],
        outbox=outbox,
        job_id="job-2",
        runner=_runner(3, []),
        stderr=io.StringIO(),
    )
    assert result == 3
    events = _stored_events(outbox)
    assert events[-1]["type"] == "omega.job.failed"
    assert events[-1]["data"]["reason"] == "exit-code:3"

    outbox2 = SQLiteOutbox(
        tmp_path / "second.sqlite3",
        producer_name=LEAF_PRODUCER_NAME,
        config=EventStreamConfig(),
    )
    result = run_wrapped_job(
        ["sleep"],
        outbox=outbox2,
        job_id="job-3",
        runner=_runner(-15, []),
        stderr=io.StringIO(),
    )
    assert result == -15
    events = _stored_events(outbox2)
    assert events[-1]["type"] == "omega.job.cancelled"
    assert events[-1]["data"]["reason"] == "signal:15"


def test_spawn_error_maps_to_failed_and_127(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)

    def missing(argv: Sequence[str]) -> int:
        raise FileNotFoundError(argv[0])

    result = run_wrapped_job(
        ["definitely-not-a-program"],
        outbox=outbox,
        job_id="job-4",
        runner=missing,
        stderr=io.StringIO(),
    )
    assert result == 127
    events = _stored_events(outbox)
    assert events[-1]["type"] == "omega.job.failed"
    assert events[-1]["data"]["reason"] == "spawn-error"


def test_argument_values_are_never_recorded(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    marker = "argv-value-must-not-appear"
    run_wrapped_job(
        ["/bin/echo", marker],
        outbox=outbox,
        job_id="job-5",
        runner=_runner(0, []),
        stderr=io.StringIO(),
    )
    for event in _stored_events(outbox):
        assert marker.encode() not in event["bytes"]


def test_secret_shaped_program_name_is_redacted_not_stored(
    tmp_path: Path,
) -> None:
    outbox = _outbox(tmp_path)
    # Assembled at runtime so no credential-shaped literal sits in the tree;
    # the shape is one the shared redactor is documented to catch.
    shaped = "sk-" + "a" * 16
    run_wrapped_job(
        [shaped],
        outbox=outbox,
        job_id="job-6",
        runner=_runner(0, []),
        stderr=io.StringIO(),
    )
    events = _stored_events(outbox)
    assert events, "the job still ran and its lifecycle was recorded"
    for event in events:
        assert shaped.encode() not in event["bytes"]


def test_secret_shaped_job_id_fails_closed_but_job_still_runs(
    tmp_path: Path,
) -> None:
    outbox = _outbox(tmp_path)
    shaped = "sk-" + "a" * 16
    calls: list[Sequence[str]] = []
    stderr = io.StringIO()
    result = run_wrapped_job(
        ["/usr/bin/true"],
        outbox=outbox,
        job_id=shaped,
        runner=_runner(0, calls),
        stderr=stderr,
    )
    assert result == 0
    assert calls == [["/usr/bin/true"]]
    assert "could not record" in stderr.getvalue()
    assert _stored_events(outbox) == []


class _BrokenOutbox:
    """Duck-typed outbox whose appends always fail (disk gone, etc.)."""

    producer_name = LEAF_PRODUCER_NAME

    def transaction(self) -> Any:
        raise RuntimeError("outbox unavailable")


def test_append_failure_never_breaks_the_job() -> None:
    calls: list[Sequence[str]] = []
    stderr = io.StringIO()
    result = run_wrapped_job(
        ["/usr/bin/true"],
        outbox=_BrokenOutbox(),  # type: ignore[arg-type]
        job_id="job-7",
        runner=_runner(5, calls),
        stderr=stderr,
    )
    assert result == 5
    assert calls == [["/usr/bin/true"]]
    assert stderr.getvalue().count("could not record") == 3


def test_empty_command_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="requires a command"):
        run_wrapped_job([], outbox=_outbox(tmp_path), runner=_runner(0, []))
