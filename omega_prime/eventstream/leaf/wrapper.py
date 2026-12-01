"""Job wrapper source: run a command, emit its omega.job.* lifecycle.

The wrapper observes metadata only: the wrapped program's name and its
exit code. Argument values, environment and output are never read into
an event. Events are appended to the leaf outbox; the leaf daemon relays
them. A failed append never changes the wrapped command's behaviour or
exit code — the event stream must not break the job.
"""

from __future__ import annotations

import subprocess
import sys
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from omega_prime.eventstream.envelope import CloudEvent, PublishRequest
from omega_prime.eventstream.leaf import LEAF_PRODUCER_NAME
from omega_prime.eventstream.outbox import SQLiteOutbox
from omega_prime.eventstream.taxonomy import get_event_type, schema_uri_for_type

SOURCE_URI = "urn:omega:eventstream:leaf-wrapper"
ACTOR = LEAF_PRODUCER_NAME
SPAWN_ERROR_EXIT_CODE = 127

Runner = Callable[[Sequence[str]], int]


def _subprocess_runner(argv: Sequence[str]) -> int:
    proc = subprocess.Popen(list(argv))
    try:
        return proc.wait()
    except KeyboardInterrupt:
        # The child shares the terminal signal; collect its final status so
        # the terminal event reflects how the job actually ended.
        return proc.wait()


def job_event(
    event_type: str,
    data: dict[str, str],
    *,
    job_id: str,
    now: datetime,
) -> CloudEvent:
    """Build one taxonomy-valid omega.job.* CloudEvent keyed by job id."""
    return CloudEvent.model_validate(
        {
            "specversion": "1.0",
            "id": uuid.uuid4().hex,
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


class _Appender:
    """Append helper that records failures instead of raising into the job."""

    def __init__(self, outbox: SQLiteOutbox, *, stderr: TextIO) -> None:
        self._outbox = outbox
        self._stderr = stderr
        self.failures: list[str] = []

    def append(self, event_type: str, data: dict[str, str], *, job_id: str) -> bool:
        try:
            event = job_event(event_type, data, job_id=job_id, now=datetime.now(UTC))
            request = PublishRequest(
                event=event,
                topic=get_event_type(event_type).topic,
                key=job_id,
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
    appender = _Appender(outbox, stderr=err)
    base = {"job_id": resolved_job_id, "actor": ACTOR}
    appender.append(
        "omega.job.queued",
        {**base, "state": "queued", "queue": program},
        job_id=resolved_job_id,
    )
    appender.append(
        "omega.job.started",
        {**base, "state": "started", "worker": ACTOR},
        job_id=resolved_job_id,
    )
    try:
        exit_code = run(argv)
    except OSError:
        appender.append(
            "omega.job.failed",
            {**base, "state": "failed", "reason": "spawn-error"},
            job_id=resolved_job_id,
        )
        return SPAWN_ERROR_EXIT_CODE
    if exit_code == 0:
        appender.append(
            "omega.job.succeeded",
            {**base, "state": "succeeded", "result_ref": f"exit-code:{exit_code}"},
            job_id=resolved_job_id,
        )
    elif exit_code > 0:
        appender.append(
            "omega.job.failed",
            {**base, "state": "failed", "reason": f"exit-code:{exit_code}"},
            job_id=resolved_job_id,
        )
    else:
        appender.append(
            "omega.job.cancelled",
            {**base, "state": "cancelled", "reason": f"signal:{-exit_code}"},
            job_id=resolved_job_id,
        )
    return exit_code
