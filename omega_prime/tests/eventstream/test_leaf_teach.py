"""Leaf teach-wrapper tests: retained/failed events, classes only, keyed by bank."""

from __future__ import annotations

import asyncio
import io
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from omega_prime.eventstream.config import EventStreamConfig
from omega_prime.eventstream.leaf import LEAF_PRODUCER_NAME
from omega_prime.eventstream.leaf.teach import (
    resolve_teach_bank,
    run_wrapped_teach,
    run_wrapped_teach_command,
)
from omega_prime.eventstream.outbox import SQLiteOutbox

BANK = "omega-probe-bank"


def _outbox(tmp_path: Path) -> SQLiteOutbox:
    return SQLiteOutbox(
        tmp_path / "leaf-outbox.sqlite3",
        producer_name=LEAF_PRODUCER_NAME,
        config=EventStreamConfig(),
    )


def _stored(outbox: SQLiteOutbox) -> list[dict[str, Any]]:
    async def collect() -> list[dict[str, Any]]:
        records = await outbox.pending()
        return [
            {
                "type": record.event.type,
                "key": record.key,
                "topic": record.topic,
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


def test_teach_success_emits_retained_keyed_by_bank(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    result = run_wrapped_teach(
        ["/opt/tools/hindsight-teach"],
        outbox=outbox,
        bank=BANK,
        record_id="rec-1",
        runner=_runner(0, []),
        stderr=io.StringIO(),
    )
    assert result == 0
    events = _stored(outbox)
    assert [event["type"] for event in events] == ["omega.mem.hindsight.retained"]
    assert events[0]["key"] == BANK
    assert events[0]["topic"] == "persistent://omega/memory/hindsight"
    assert events[0]["data"] == {
        "bank": BANK,
        "record_id": "rec-1",
        "source": "hindsight-teach",
        "text": "exit-code:0",
    }


def test_teach_failure_emits_reason_class_only(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    result = run_wrapped_teach(
        ["teach"],
        outbox=outbox,
        bank=BANK,
        record_id="rec-2",
        runner=_runner(3, []),
        stderr=io.StringIO(),
    )
    assert result == 3
    events = _stored(outbox)
    assert [event["type"] for event in events] == ["omega.mem.hindsight.teach_failed"]
    assert events[0]["data"] == {
        "bank": BANK,
        "record_id": "rec-2",
        "reason": "exit-code:3",
    }

    outbox2 = SQLiteOutbox(
        tmp_path / "second.sqlite3",
        producer_name=LEAF_PRODUCER_NAME,
        config=EventStreamConfig(),
    )
    result = run_wrapped_teach(
        ["teach"],
        outbox=outbox2,
        bank=BANK,
        runner=_runner(-9, []),
        stderr=io.StringIO(),
    )
    assert result == -9
    events = _stored(outbox2)
    assert events[0]["data"]["reason"] == "signal:9"


def test_teach_spawn_error_maps_to_failed_and_127(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)

    def missing(argv: Sequence[str]) -> int:
        raise FileNotFoundError(argv[0])

    result = run_wrapped_teach(
        ["definitely-not-a-program"],
        outbox=outbox,
        bank=BANK,
        runner=missing,
        stderr=io.StringIO(),
    )
    assert result == 127
    events = _stored(outbox)
    assert events[0]["type"] == "omega.mem.hindsight.teach_failed"
    assert events[0]["data"]["reason"] == "spawn-error"


def test_teach_output_never_reaches_the_event(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    # Assembled at runtime so no credential-shaped literal sits in the tree.
    secret_shaped = "sk-" + "b" * 24
    result = run_wrapped_teach(
        ["/bin/sh", "-c", f"echo {secret_shaped}; exit 3"],
        outbox=outbox,
        bank=BANK,
        stderr=io.StringIO(),
    )
    assert result == 3
    events = _stored(outbox)
    assert events, "the failure was still recorded"
    for event in events:
        assert secret_shaped.encode() not in event["bytes"]


def test_teach_argument_values_are_never_recorded(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    marker = "teach-content-must-not-appear"
    run_wrapped_teach(
        ["teach", marker],
        outbox=outbox,
        bank=BANK,
        runner=_runner(0, []),
        stderr=io.StringIO(),
    )
    for event in _stored(outbox):
        assert marker.encode() not in event["bytes"]


class _BrokenOutbox:
    """Duck-typed outbox whose appends always fail (disk gone, etc.)."""

    producer_name = LEAF_PRODUCER_NAME

    def transaction(self) -> Any:
        raise RuntimeError("outbox unavailable")


def test_teach_append_failure_never_breaks_the_invocation() -> None:
    calls: list[Sequence[str]] = []
    stderr = io.StringIO()
    result = run_wrapped_teach(
        ["teach"],
        outbox=_BrokenOutbox(),  # type: ignore[arg-type]
        bank=BANK,
        runner=_runner(5, calls),
        stderr=stderr,
    )
    assert result == 5
    assert calls == [["teach"]]
    assert "could not record" in stderr.getvalue()


def test_teach_bank_resolution() -> None:
    env = {"OMEGA_EVENTSTREAM_LEAF_TEACH_BANK": "env-bank"}
    assert resolve_teach_bank("explicit-bank", env) == "explicit-bank"
    assert resolve_teach_bank(None, env) == "env-bank"
    assert resolve_teach_bank(None, {}) is None


def test_teach_command_without_bank_runs_unrecorded(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    calls: list[Sequence[str]] = []
    stderr = io.StringIO()
    result = run_wrapped_teach_command(
        ["teach"],
        outbox=outbox,
        runner=_runner(4, calls),
        stderr=stderr,
        environ={},
    )
    assert result == 4
    assert calls == [["teach"]]
    assert "teach bank not configured" in stderr.getvalue()
    assert _stored(outbox) == []


def test_teach_command_uses_env_bank(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    result = run_wrapped_teach_command(
        ["teach"],
        outbox=outbox,
        runner=_runner(0, []),
        stderr=io.StringIO(),
        environ={"OMEGA_EVENTSTREAM_LEAF_TEACH_BANK": BANK},
    )
    assert result == 0
    events = _stored(outbox)
    assert [event["type"] for event in events] == ["omega.mem.hindsight.retained"]
    assert events[0]["key"] == BANK


def test_cli_wrap_teach_family(tmp_path: Path, monkeypatch: Any) -> None:
    from omega_prime.engine.cli import main as engine_main

    outbox_path = tmp_path / "cli-outbox.sqlite3"
    monkeypatch.setenv("OMEGA_EVENTSTREAM_LEAF_OUTBOX", str(outbox_path))
    assert (
        engine_main(
            [
                "eventstream",
                "wrap",
                "--family",
                "teach",
                "--bank",
                BANK,
                "--",
                "/bin/true",
            ]
        )
        == 0
    )
    assert (
        engine_main(
            [
                "eventstream",
                "wrap",
                "--family",
                "teach",
                "--bank",
                BANK,
                "--",
                "/bin/false",
            ]
        )
        == 1
    )
    outbox = SQLiteOutbox(
        outbox_path,
        producer_name=LEAF_PRODUCER_NAME,
        config=EventStreamConfig(),
    )
    events = _stored(outbox)
    assert [event["type"] for event in events] == [
        "omega.mem.hindsight.retained",
        "omega.mem.hindsight.teach_failed",
    ]
    assert all(event["key"] == BANK for event in events)
