"""Leaf wrapper tests: job family sequences plus the CI family (106-03)."""

from __future__ import annotations

import io
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from omega_prime.eventstream.config import EventStreamConfig
from omega_prime.eventstream.leaf import LEAF_PRODUCER_NAME
from omega_prime.eventstream.leaf.wrapper import (
    CiContext,
    derive_ci_context,
    repo_slug,
    run_wrapped_ci,
    run_wrapped_ci_command,
    run_wrapped_job,
)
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


# -- CI family -----------------------------------------------------------------


def _pr_context() -> CiContext:
    return CiContext(
        repo="acme/widgets",
        run_id="run-1",
        head_sha="abc123",
        pr_number=106,
    )


def _branch_context() -> CiContext:
    return CiContext(
        repo="acme/widgets",
        run_id="run-2",
        head_sha="def456",
        branch="main",
    )


def test_ci_pr_success_sequence_and_key(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    result = run_wrapped_ci(
        ["make", "test"],
        outbox=outbox,
        context=_pr_context(),
        runner=_runner(0, []),
        stderr=io.StringIO(),
    )
    assert result == 0
    events = _stored_events(outbox)
    assert [event["type"] for event in events] == [
        "omega.ci.run.started",
        "omega.ci.run.passed",
    ]
    assert all(event["key"] == "acme/widgets#106" for event in events)
    assert events[0]["data"] == {
        "repo": "acme/widgets",
        "number": 106,
        "run_id": "run-1",
        "head_sha": "abc123",
        "actor": LEAF_PRODUCER_NAME,
        "status": "in_progress",
    }
    assert events[1]["data"]["conclusion"] == "success"


def test_ci_pr_failure_and_signal_conclusions(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    result = run_wrapped_ci(
        ["make"],
        outbox=outbox,
        context=_pr_context(),
        runner=_runner(3, []),
        stderr=io.StringIO(),
    )
    assert result == 3
    events = _stored_events(outbox)
    assert events[-1]["type"] == "omega.ci.run.failed"
    assert events[-1]["data"]["conclusion"] == "failure"

    outbox2 = SQLiteOutbox(
        tmp_path / "second.sqlite3",
        producer_name=LEAF_PRODUCER_NAME,
        config=EventStreamConfig(),
    )
    result = run_wrapped_ci(
        ["make"],
        outbox=outbox2,
        context=_pr_context(),
        runner=_runner(-9, []),
        stderr=io.StringIO(),
    )
    assert result == -9
    events = _stored_events(outbox2)
    assert events[-1]["type"] == "omega.ci.run.failed"
    assert events[-1]["data"]["conclusion"] == "cancelled"


def test_ci_branch_emits_terminal_only_with_branch_key(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    result = run_wrapped_ci(
        ["make"],
        outbox=outbox,
        context=_branch_context(),
        runner=_runner(0, []),
        stderr=io.StringIO(),
    )
    assert result == 0
    events = _stored_events(outbox)
    # The taxonomy defines no branch started type; none is invented.
    assert [event["type"] for event in events] == ["omega.ci.branch.passed"]
    assert events[0]["key"] == "acme/widgets@main"
    assert events[0]["data"]["branch"] == "main"
    assert "number" not in events[0]["data"]

    outbox2 = SQLiteOutbox(
        tmp_path / "second.sqlite3",
        producer_name=LEAF_PRODUCER_NAME,
        config=EventStreamConfig(),
    )
    result = run_wrapped_ci(
        ["make"],
        outbox=outbox2,
        context=_branch_context(),
        runner=_runner(1, []),
        stderr=io.StringIO(),
    )
    assert result == 1
    events = _stored_events(outbox2)
    assert [event["type"] for event in events] == ["omega.ci.branch.failed"]
    assert events[0]["data"]["conclusion"] == "failure"


def test_ci_spawn_error_maps_to_failed_and_127(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)

    def missing(argv: Sequence[str]) -> int:
        raise FileNotFoundError(argv[0])

    result = run_wrapped_ci(
        ["definitely-not-a-program"],
        outbox=outbox,
        context=_pr_context(),
        runner=missing,
        stderr=io.StringIO(),
    )
    assert result == 127
    events = _stored_events(outbox)
    assert [event["type"] for event in events] == [
        "omega.ci.run.started",
        "omega.ci.run.failed",
    ]
    assert events[-1]["data"]["conclusion"] == "failure"


def test_ci_context_requires_exactly_one_key_context(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    both = CiContext(
        repo="acme/widgets", run_id="r", head_sha="abc", pr_number=1, branch="main"
    )
    with pytest.raises(ValueError, match="exactly one"):
        run_wrapped_ci(
            ["make"],
            outbox=outbox,
            context=both,
            runner=_runner(0, []),
            stderr=io.StringIO(),
        )
    neither = CiContext(repo="acme/widgets", run_id="r", head_sha="abc")
    with pytest.raises(ValueError, match="exactly one"):
        run_wrapped_ci(
            ["make"],
            outbox=outbox,
            context=neither,
            runner=_runner(0, []),
            stderr=io.StringIO(),
        )


def test_ci_argument_values_are_never_recorded(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    marker = "ci-argv-value-must-not-appear"
    run_wrapped_ci(
        ["/bin/echo", marker],
        outbox=outbox,
        context=_pr_context(),
        runner=_runner(0, []),
        stderr=io.StringIO(),
    )
    for event in _stored_events(outbox):
        assert marker.encode() not in event["bytes"]


def test_repo_slug_parsing() -> None:
    assert repo_slug("https://github.com/acme/widgets.git") == "acme/widgets"
    assert repo_slug("https://github.com/acme/widgets") == "acme/widgets"
    assert repo_slug("git@github.com:acme/widgets.git") == "acme/widgets"
    assert repo_slug("ssh://git@github.com/acme/widgets.git") == "acme/widgets"
    assert repo_slug("/srv/git/widgets.git") is None
    assert repo_slug("widgets") is None
    assert repo_slug("") is None


def _fake_git(mapping: dict[tuple[str, ...], str]) -> Any:
    def query(args: Sequence[str], cwd: Path) -> str:
        key = tuple(args)
        if key in mapping:
            return mapping[key]
        raise subprocess.CalledProcessError(1, "git")

    return query


def test_derive_ci_context_from_checkout() -> None:
    git = _fake_git(
        {
            ("rev-parse", "HEAD"): "cafe123",
            ("remote", "get-url", "origin"): "https://github.com/acme/widgets.git",
            ("symbolic-ref", "--quiet", "--short", "HEAD"): "feature/x",
        }
    )
    context = derive_ci_context(cwd=Path("/repo"), git=git, run_id="run-9")
    assert context is not None
    assert context.repo == "acme/widgets"
    assert context.head_sha == "cafe123"
    assert context.branch == "feature/x"
    assert context.pr_number is None


def test_derive_ci_context_pr_supplied_skips_branch() -> None:
    git = _fake_git(
        {
            ("rev-parse", "HEAD"): "cafe123",
            ("remote", "get-url", "origin"): "git@github.com:acme/widgets.git",
        }
    )
    context = derive_ci_context(cwd=Path("/repo"), git=git, pr_number=7)
    assert context is not None
    assert context.pr_number == 7
    assert context.branch is None


def test_derive_ci_context_detached_head_without_pr_is_none() -> None:
    git = _fake_git(
        {
            ("rev-parse", "HEAD"): "cafe123",
            ("remote", "get-url", "origin"): "https://github.com/acme/widgets.git",
            # symbolic-ref absent from the mapping: raises (detached HEAD).
        }
    )
    assert derive_ci_context(cwd=Path("/repo"), git=git) is None


def test_derive_ci_context_missing_origin_is_none() -> None:
    git = _fake_git({("rev-parse", "HEAD"): "cafe123"})
    assert derive_ci_context(cwd=Path("/repo"), git=git) is None


def test_ci_command_underivable_context_runs_unrecorded(tmp_path: Path) -> None:
    outbox = _outbox(tmp_path)
    git = _fake_git({})  # every git query fails: not a checkout
    calls: list[Sequence[str]] = []
    stderr = io.StringIO()
    result = run_wrapped_ci_command(
        ["/usr/bin/true"],
        outbox=outbox,
        cwd=tmp_path,
        runner=_runner(5, calls),
        stderr=stderr,
        git=git,
    )
    assert result == 5
    assert calls == [["/usr/bin/true"]]
    assert "ci context unavailable" in stderr.getvalue()
    assert _stored_events(outbox) == []


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def test_cli_wrap_ci_family_against_a_real_checkout(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from omega_prime.engine.cli import main as engine_main

    repo = tmp_path / "checkout"
    repo.mkdir()
    _git(repo, "init", "-b", "probe-branch")
    _git(repo, "config", "user.email", "probe@example.invalid")
    _git(repo, "config", "user.name", "probe")
    (repo / "file.txt").write_text("x", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-m", "probe")
    _git(repo, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    head_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    outbox_path = tmp_path / "cli-outbox.sqlite3"
    monkeypatch.setenv("OMEGA_EVENTSTREAM_LEAF_OUTBOX", str(outbox_path))
    monkeypatch.chdir(repo)
    # PR context: started + passed, keyed repo#pr, SHA from the checkout.
    assert (
        engine_main(
            ["eventstream", "wrap", "--family", "ci", "--pr", "42", "--", "/bin/true"]
        )
        == 0
    )
    # Branch context: terminal only, keyed repo@branch.
    assert (
        engine_main(["eventstream", "wrap", "--family", "ci", "--", "/bin/false"]) == 1
    )
    outbox = SQLiteOutbox(
        outbox_path,
        producer_name=LEAF_PRODUCER_NAME,
        config=EventStreamConfig(),
    )
    events = _stored_events(outbox)
    assert [event["type"] for event in events] == [
        "omega.ci.run.started",
        "omega.ci.run.passed",
        "omega.ci.branch.failed",
    ]
    assert events[0]["key"] == "acme/widgets#42"
    assert events[0]["data"]["head_sha"] == head_sha
    assert events[2]["key"] == "acme/widgets@probe-branch"
    assert events[2]["data"]["head_sha"] == head_sha
    assert events[2]["data"]["conclusion"] == "failure"
