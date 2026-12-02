"""Teach wrapper: a Hindsight teach invocation -> omega.mem.hindsight.*.

This is a thin specialization of the command wrapper (plan 106-03),
not a second wrapper implementation: it reuses the wrapper's
appender and guarantees. The wrapper observes the teach invocation's
exit status only:

- exit 0 -> ``omega.mem.hindsight.retained``
- exit nonzero / signal / spawn failure -> ``omega.mem.hindsight.
  teach_failed`` with the sanitized reason class only
  (``exit-code:<n>``, ``signal:<n>``, ``spawn-error``).

Events are keyed by bank (the taxonomy's ``bank`` key rule). The bank
comes from leaf configuration: the ``--bank`` option, else the
``OMEGA_EVENTSTREAM_LEAF_TEACH_BANK`` env var in the leaf's env file.
``record_id`` is minted per invocation by the wrapper — it identifies
this teach attempt, not any record inside the bank.

The taxonomy's retained payload requires a ``text`` field. The
wrapper never reads the teach invocation's input or output, so it
cannot honestly carry taught content — and must not: teach content
in an event is exactly the disclosure the plan forbids. The field
therefore carries the exit-status class (``exit-code:0``), a status
token in the same style as the job family's ``result_ref``, and the
module says so plainly rather than dressing it up as content. The
failure payload likewise carries the reason class only. The library's
envelope redaction remains as the second layer at the boundary.
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TextIO

from omega_prime.eventstream.leaf.wrapper import (
    SPAWN_ERROR_EXIT_CODE,
    OutboxAppender,
    Runner,
    _subprocess_runner,
)
from omega_prime.eventstream.outbox import SQLiteOutbox
from omega_prime.eventstream.taxonomy import derive_key

SOURCE_URI = "urn:omega:eventstream:leaf-teach"
TEACH_BANK_ENV = "OMEGA_EVENTSTREAM_LEAF_TEACH_BANK"
RETAINED_TYPE = "omega.mem.hindsight.retained"
TEACH_FAILED_TYPE = "omega.mem.hindsight.teach_failed"


def resolve_teach_bank(
    explicit: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Bank identity: explicit option, then the leaf env contract."""
    if explicit:
        return explicit
    env = os.environ if environ is None else environ
    return env.get(TEACH_BANK_ENV) or None


def run_wrapped_teach(
    argv: Sequence[str],
    *,
    outbox: SQLiteOutbox,
    bank: str,
    record_id: str | None = None,
    runner: Runner | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run a teach invocation and emit its retained/teach_failed event.

    Returns the invocation's exit code. Append failures never change
    the invocation's behaviour or exit code (wrapper guarantee).
    """
    if not argv:
        raise ValueError("wrap requires a command to run")
    if not bank:
        raise ValueError("teach wrap requires a bank")
    run = runner if runner is not None else _subprocess_runner
    err = stderr if stderr is not None else sys.stderr
    appender = OutboxAppender(outbox, stderr=err)
    resolved_record_id = record_id or uuid.uuid4().hex
    program = Path(argv[0]).name

    def emit_failed(reason: str) -> None:
        payload = {"bank": bank, "record_id": resolved_record_id, "reason": reason}
        appender.append(
            TEACH_FAILED_TYPE,
            payload,
            key=derive_key(TEACH_FAILED_TYPE, payload),
            subject=bank,
            source_uri=SOURCE_URI,
        )

    try:
        exit_code = run(argv)
    except OSError:
        emit_failed("spawn-error")
        return SPAWN_ERROR_EXIT_CODE
    if exit_code == 0:
        payload = {
            "bank": bank,
            "record_id": resolved_record_id,
            "source": program,
            "text": f"exit-code:{exit_code}",
        }
        appender.append(
            RETAINED_TYPE,
            payload,
            key=derive_key(RETAINED_TYPE, payload),
            subject=bank,
            source_uri=SOURCE_URI,
        )
    elif exit_code > 0:
        emit_failed(f"exit-code:{exit_code}")
    else:
        emit_failed(f"signal:{-exit_code}")
    return exit_code


def run_wrapped_teach_command(
    argv: Sequence[str],
    *,
    outbox: SQLiteOutbox,
    bank: str | None = None,
    record_id: str | None = None,
    runner: Runner | None = None,
    stderr: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Teach-family entry point: resolve the bank, wrap, or run unrecorded.

    Without a bank there is no honest key for the event, so — like
    the CI family's underivable context — the invocation still runs
    and the omission is reported on stderr.
    """
    if not argv:
        raise ValueError("wrap requires a command to run")
    err = stderr if stderr is not None else sys.stderr
    resolved_bank = resolve_teach_bank(bank, environ)
    if resolved_bank is None:
        err.write(
            "omega eventstream wrap: teach bank not configured "
            f"(--bank or {TEACH_BANK_ENV}); running without recording "
            "teach events\n"
        )
        run = runner if runner is not None else _subprocess_runner
        try:
            return run(argv)
        except OSError:
            return SPAWN_ERROR_EXIT_CODE
    return run_wrapped_teach(
        argv,
        outbox=outbox,
        bank=resolved_bank,
        record_id=record_id,
        runner=runner,
        stderr=stderr,
    )
