"""Command wrapper: run a command, emit its lifecycle as events.

The wrapper is one mechanism with three event families (plan 106-03
keeps the source count honest: one wrapper, three families):

- ``job`` (plan 106-01, the default): emits ``omega.job.queued`` ->
  ``started`` -> exactly one terminal event, keyed by job id.
- ``ci``: emits ``omega.ci.run.started`` -> ``passed``/``failed`` for
  a run with pull-request context, keyed ``repo#pr``; without PR
  context it emits the terminal ``omega.ci.branch.passed``/``failed``
  keyed ``repo@branch`` (the taxonomy has no branch started type, so
  none is invented). Keys are derived by ``taxonomy.derive_key`` from
  the validated payload, never by the wrapper itself.
- ``teach``: lives in :mod:`omega_prime.eventstream.leaf.teach` and
  reuses this module's appender.

The wrapper observes metadata only: the wrapped program's name and
its exit code. Argument values, environment and output are never
read into an event. For the CI family the payload identity (repo,
head SHA, branch) is derived from the git checkout the wrapper runs
in — read from git, never invented; when it cannot be derived, the
command still runs and no CI events are recorded. Events are
appended to the leaf outbox; the leaf daemon relays them. A failed
append never changes the wrapped command's behaviour or exit code —
the event stream must not break the job.
"""

from __future__ import annotations

import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from omega_prime.eventstream.envelope import CloudEvent, PublishRequest
from omega_prime.eventstream.leaf import LEAF_PRODUCER_NAME
from omega_prime.eventstream.outbox import SQLiteOutbox
from omega_prime.eventstream.taxonomy import (
    derive_key,
    get_event_type,
    schema_uri_for_type,
)

SOURCE_URI = "urn:omega:eventstream:leaf-wrapper"
ACTOR = LEAF_PRODUCER_NAME
SPAWN_ERROR_EXIT_CODE = 127

Runner = Callable[[Sequence[str]], int]
GitQuery = Callable[[Sequence[str], Path], str]


def _subprocess_runner(argv: Sequence[str]) -> int:
    proc = subprocess.Popen(list(argv))
    try:
        return proc.wait()
    except KeyboardInterrupt:
        # The child shares the terminal signal; collect its final status so
        # the terminal event reflects how the job actually ended.
        return proc.wait()


def family_event(
    event_type: str,
    data: Mapping[str, Any],
    *,
    key: str,
    subject: str,
    now: datetime,
    source_uri: str = SOURCE_URI,
) -> CloudEvent:
    """Build one taxonomy-valid CloudEvent for any wrapper family."""
    return CloudEvent.model_validate(
        {
            "specversion": "1.0",
            "id": uuid.uuid4().hex,
            "source": source_uri,
            "type": event_type,
            "subject": subject,
            "time": now,
            "datacontenttype": "application/json",
            "dataschema": schema_uri_for_type(event_type),
            "data": data,
            "omegakey": key,
        }
    )


def job_event(
    event_type: str,
    data: dict[str, str],
    *,
    job_id: str,
    now: datetime,
) -> CloudEvent:
    """Build one taxonomy-valid omega.job.* CloudEvent keyed by job id."""
    return family_event(event_type, data, key=job_id, subject=job_id, now=now)


class OutboxAppender:
    """Append helper that records failures instead of raising into the job."""

    def __init__(self, outbox: SQLiteOutbox, *, stderr: TextIO) -> None:
        self._outbox = outbox
        self._stderr = stderr
        self.failures: list[str] = []

    def append(
        self,
        event_type: str,
        data: Mapping[str, Any],
        *,
        key: str,
        subject: str | None = None,
        source_uri: str = SOURCE_URI,
    ) -> bool:
        try:
            event = family_event(
                event_type,
                data,
                key=key,
                subject=subject if subject is not None else key,
                now=datetime.now(UTC),
                source_uri=source_uri,
            )
            request = PublishRequest(
                event=event,
                topic=get_event_type(event_type).topic,
                key=key,
                sequence_id=0,
                producer_name=self._outbox.producer_name,
            )
            with self._outbox.transaction() as connection:
                self._outbox.append(connection, request)
        except Exception as exc:
            self.failures.append(event_type)
            self._stderr.write(
                f"omega eventstream wrap: could not record {event_type} "
                f"({type(exc).__name__}); the job is unaffected\n"
            )
            return False
        return True


# Kept as the name plan 106-01 shipped; OutboxAppender is the same class.
_Appender = OutboxAppender


def run_wrapped_job(
    argv: Sequence[str],
    *,
    outbox: SQLiteOutbox,
    job_id: str | None = None,
    runner: Runner | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run ``argv`` and emit queued -> started -> exactly one terminal event.

    Returns the wrapped command's exit code. A command killed by a signal
    maps to the cancelled event; a command that cannot be spawned maps to
    failed with the conventional 127 exit code.
    """
    if not argv:
        raise ValueError("wrap requires a command to run")
    run = runner if runner is not None else _subprocess_runner
    err = stderr if stderr is not None else sys.stderr
    resolved_job_id = job_id or uuid.uuid4().hex
    program = Path(argv[0]).name
    appender = OutboxAppender(outbox, stderr=err)
    base = {"job_id": resolved_job_id, "actor": ACTOR}
    appender.append(
        "omega.job.queued",
        {**base, "state": "queued", "queue": program},
        key=resolved_job_id,
    )
    appender.append(
        "omega.job.started",
        {**base, "state": "started", "worker": ACTOR},
        key=resolved_job_id,
    )
    try:
        exit_code = run(argv)
    except OSError:
        appender.append(
            "omega.job.failed",
            {**base, "state": "failed", "reason": "spawn-error"},
            key=resolved_job_id,
        )
        return SPAWN_ERROR_EXIT_CODE
    if exit_code == 0:
        appender.append(
            "omega.job.succeeded",
            {**base, "state": "succeeded", "result_ref": f"exit-code:{exit_code}"},
            key=resolved_job_id,
        )
    elif exit_code > 0:
        appender.append(
            "omega.job.failed",
            {**base, "state": "failed", "reason": f"exit-code:{exit_code}"},
            key=resolved_job_id,
        )
    else:
        appender.append(
            "omega.job.cancelled",
            {**base, "state": "cancelled", "reason": f"signal:{-exit_code}"},
            key=resolved_job_id,
        )
    return exit_code


# ---------------------------------------------------------------------------
# CI family: omega.ci.run.* (PR context) / omega.ci.branch.* (branch only).
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CiContext:
    """The identity a wrapped CI run can honestly report.

    Exactly one of ``pr_number`` / ``branch`` is set: PR context keys
    events ``repo#pr``; branch-only context keys them ``repo@branch``.
    """

    repo: str
    run_id: str
    head_sha: str
    actor: str = ACTOR
    pr_number: int | None = None
    branch: str | None = None


def _git_query(args: Sequence[str], cwd: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def repo_slug(remote: str) -> str | None:
    """Derive the repo slug (``owner/name`` path) from a git remote URL.

    Returns None for anything that does not carry a host and a path —
    a local path or an unparseable value is not a repo identity.
    """
    text = remote.strip()
    if not text:
        return None
    if "://" in text:
        rest = text.split("://", 1)[1]
        if "/" not in rest:
            return None
        path = rest.split("/", 1)[1]
    elif "@" in text and ":" in text:  # scp-like: git@host:owner/name
        path = text.split(":", 1)[1]
    else:
        return None
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    if not path or "/" not in path:
        return None
    return path


def derive_ci_context(
    *,
    cwd: Path,
    repo: str | None = None,
    pr_number: int | None = None,
    branch: str | None = None,
    head_sha: str | None = None,
    run_id: str | None = None,
    git: GitQuery | None = None,
) -> CiContext | None:
    """Derive CI context from explicit values, else the checkout at ``cwd``.

    Explicit values win. Missing pieces are read from git (origin
    remote -> repo slug, ``HEAD`` -> head SHA, symbolic ref -> branch).
    Returns None when any identity the taxonomy requires cannot be
    honestly established — the caller then runs the command without
    recording CI events rather than fabricating a field.
    """
    query = git if git is not None else _git_query
    sha = head_sha
    if not sha:
        try:
            sha = query(["rev-parse", "HEAD"], cwd)
        except Exception:
            return None
    if not sha:
        return None
    slug = repo
    if not slug:
        try:
            slug = repo_slug(query(["remote", "get-url", "origin"], cwd))
        except Exception:
            return None
    if not slug:
        return None
    resolved_branch = branch
    if pr_number is None and not resolved_branch:
        try:
            resolved_branch = (
                query(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd) or None
            )
        except Exception:
            resolved_branch = None
        if not resolved_branch:
            return None
    return CiContext(
        repo=slug,
        run_id=run_id or uuid.uuid4().hex,
        head_sha=sha,
        pr_number=pr_number,
        branch=resolved_branch if pr_number is None else None,
    )


def _conclusion(exit_code: int) -> str:
    if exit_code == 0:
        return "success"
    if exit_code > 0:
        return "failure"
    return "cancelled"


def run_wrapped_ci(
    argv: Sequence[str],
    *,
    outbox: SQLiteOutbox,
    context: CiContext,
    runner: Runner | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run ``argv`` and emit its omega.ci.* lifecycle for ``context``.

    PR context: ``ci.run.started`` (in_progress) then ``ci.run.passed``
    or ``ci.run.failed``. Branch context: only the terminal
    ``ci.branch.passed``/``ci.branch.failed`` — the taxonomy defines
    no branch started type. Returns the wrapped command's exit code.
    """
    if not argv:
        raise ValueError("wrap requires a command to run")
    if (context.pr_number is None) == (context.branch is None):
        raise ValueError("ci context needs exactly one of pr_number / branch")
    run = runner if runner is not None else _subprocess_runner
    err = stderr if stderr is not None else sys.stderr
    appender = OutboxAppender(outbox, stderr=err)
    if context.pr_number is not None:
        base: dict[str, Any] = {
            "repo": context.repo,
            "number": context.pr_number,
            "run_id": context.run_id,
            "head_sha": context.head_sha,
            "actor": context.actor,
        }
        started = {**base, "status": "in_progress"}
        appender.append(
            "omega.ci.run.started",
            started,
            key=derive_key("omega.ci.run.started", started),
        )
        passed_type, failed_type = "omega.ci.run.passed", "omega.ci.run.failed"
    else:
        base = {
            "repo": context.repo,
            "branch": context.branch,
            "run_id": context.run_id,
            "head_sha": context.head_sha,
            "actor": context.actor,
        }
        passed_type, failed_type = "omega.ci.branch.passed", "omega.ci.branch.failed"
    try:
        exit_code = run(argv)
    except OSError:
        payload = {**base, "conclusion": "failure"}
        appender.append(failed_type, payload, key=derive_key(failed_type, payload))
        return SPAWN_ERROR_EXIT_CODE
    terminal = passed_type if exit_code == 0 else failed_type
    payload = {**base, "conclusion": _conclusion(exit_code)}
    appender.append(terminal, payload, key=derive_key(terminal, payload))
    return exit_code


def run_wrapped_ci_command(
    argv: Sequence[str],
    *,
    outbox: SQLiteOutbox,
    cwd: Path,
    repo: str | None = None,
    pr_number: int | None = None,
    branch: str | None = None,
    head_sha: str | None = None,
    run_id: str | None = None,
    runner: Runner | None = None,
    stderr: TextIO | None = None,
    git: GitQuery | None = None,
) -> int:
    """CI-family entry point: derive context, wrap, or run unrecorded.

    When the CI identity cannot be honestly derived (not a checkout,
    no origin, detached HEAD without PR/branch context), the command
    still runs — the wrapper never breaks the job — and the omission
    is reported on stderr instead of being papered over with invented
    payload fields.
    """
    if not argv:
        raise ValueError("wrap requires a command to run")
    err = stderr if stderr is not None else sys.stderr
    context = derive_ci_context(
        cwd=cwd,
        repo=repo,
        pr_number=pr_number,
        branch=branch,
        head_sha=head_sha,
        run_id=run_id,
        git=git,
    )
    if context is None:
        err.write(
            "omega eventstream wrap: ci context unavailable (repo, head "
            "SHA or branch not derivable); running without recording "
            "ci events\n"
        )
        run = runner if runner is not None else _subprocess_runner
        try:
            return run(argv)
        except OSError:
            return SPAWN_ERROR_EXIT_CODE
    return run_wrapped_ci(
        argv, outbox=outbox, context=context, runner=runner, stderr=stderr
    )
