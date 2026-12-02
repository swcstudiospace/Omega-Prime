"""On-demand operator commands for eventstream."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence

from omega_prime.credentials.redact import REDACTED, redact_value
from omega_prime.eventstream.config import EventStreamConfig

_SENSITIVE_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "apikey",
        "secret",
        "password",
        "authorization",
        "auth",
        "credential",
    }
)


def _sanitize_for_emit(value: object) -> object:
    """Redact secret-shaped strings and values under credential key names."""
    if isinstance(value, dict):
        sanitized: dict[object, object] = {}
        for key, item in value.items():
            if isinstance(key, str) and key.lower() in _SENSITIVE_KEYS:
                sanitized[key] = REDACTED
            else:
                sanitized[key] = _sanitize_for_emit(item)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_for_emit(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_for_emit(item) for item in value)
    return redact_value(value)


def _emit(value: object) -> None:
    safe_value = _sanitize_for_emit(value)
    serialized = json.dumps(
        safe_value,
        ensure_ascii=False,
        separators=(",", ":"),
        default=lambda item: str(redact_value(str(item))),
    )
    sys.stdout.write(f"{redact_value(serialized)}\n")


async def _admin_operation(operation: str, config: EventStreamConfig) -> object:
    from omega_prime.eventstream.admin import PulsarAdminPort

    admin = PulsarAdminPort()
    try:
        await admin.configure(config)
        if operation == "apply":
            result = await admin.reconcile(dry_run=False)
            return {
                "operation": operation,
                "dry_run": result.dry_run,
                "changes": list(result.changes),
                "actions": [
                    {
                        "method": item.method,
                        "path": item.path,
                        "description": item.description,
                    }
                    for item in result.actions
                ],
            }
        if operation == "dry-run":
            result = await admin.reconcile(dry_run=True)
            return {
                "operation": "apply",
                "dry_run": True,
                "changes": list(result.changes),
                "actions": [
                    {
                        "method": item.method,
                        "path": item.path,
                        "description": item.description,
                    }
                    for item in result.actions
                ],
            }
        return {"operation": operation, "status": await admin.status()}
    finally:
        await admin.close()


async def _tail(topic: str, config: EventStreamConfig) -> None:
    from omega_prime.eventstream.adapters.pulsar import PulsarEventBus

    bus = PulsarEventBus(config)
    reader = None
    try:
        reader = await bus.read(topic, start_at=0)
        while True:
            delivery = await reader.read()
            _emit(
                {
                    "topic": delivery.topic,
                    "key": delivery.key,
                    "event": json.loads(delivery.event.to_bytes()),
                }
            )
    finally:
        try:
            if reader is not None:
                await reader.close()
        finally:
            await bus.close()


def _leaf(outbox_arg: str | None, config: EventStreamConfig) -> int:
    from omega_prime.eventstream.leaf.daemon import (
        resolve_outbox_path,
        resolve_producer_name,
        run_leaf,
    )

    return run_leaf(
        config,
        resolve_outbox_path(outbox_arg),
        producer_name=resolve_producer_name(),
    )


def _wrap(
    command: list[str],
    outbox_arg: str | None,
    job_id: str | None,
    family: str,
    config: EventStreamConfig,
    *,
    pr: int | None = None,
    repo: str | None = None,
    branch: str | None = None,
    head_sha: str | None = None,
    run_id: str | None = None,
    bank: str | None = None,
) -> int:
    from pathlib import Path

    from omega_prime.eventstream.leaf.daemon import (
        resolve_outbox_path,
        resolve_producer_name,
    )
    from omega_prime.eventstream.leaf.wrapper import run_wrapped_job
    from omega_prime.eventstream.outbox import SQLiteOutbox

    argv = list(command)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        raise ValueError("wrap requires a command after --")
    outbox_path = resolve_outbox_path(outbox_arg)
    outbox_path.parent.mkdir(parents=True, exist_ok=True)
    outbox = SQLiteOutbox(
        outbox_path,
        producer_name=resolve_producer_name(),
        config=config,
    )
    if family == "ci":
        from omega_prime.eventstream.leaf.wrapper import run_wrapped_ci_command

        return run_wrapped_ci_command(
            argv,
            outbox=outbox,
            cwd=Path.cwd(),
            repo=repo,
            pr_number=pr,
            branch=branch,
            head_sha=head_sha,
            run_id=run_id,
        )
    if family == "teach":
        from omega_prime.eventstream.leaf.teach import run_wrapped_teach_command

        return run_wrapped_teach_command(argv, outbox=outbox, bank=bank)
    return run_wrapped_job(argv, outbox=outbox, job_id=job_id)


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = tuple(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog="omega eventstream")
    commands = parser.add_subparsers(dest="operation", required=True)
    apply = commands.add_parser("apply", help="Reconcile eventstream topology")
    apply.add_argument("--dry-run", action="store_true")
    commands.add_parser("status", help="Read eventstream topology status")
    tail = commands.add_parser("tail", help="Read events from an explicit topic")
    tail.add_argument("topic")
    leaf = commands.add_parser("leaf", help="Run the VPS leaf publisher daemon")
    leaf.add_argument("--outbox", help="Leaf outbox database path")
    wrap = commands.add_parser(
        "wrap",
        help="Run a command and emit its lifecycle events "
        "(job family by default; --family ci|teach for CI runs and "
        "Hindsight teach invocations)",
    )
    wrap.add_argument("--outbox", help="Leaf outbox database path")
    wrap.add_argument("--job-id", help="Job id to key the lifecycle events by")
    wrap.add_argument(
        "--family",
        choices=("job", "ci", "teach"),
        default="job",
        help="Event family to emit (default: job)",
    )
    wrap.add_argument("--pr", type=int, help="CI family: pull request number")
    wrap.add_argument("--repo", help="CI family: repo slug (else from git origin)")
    wrap.add_argument("--branch", help="CI family: branch (else from git HEAD)")
    wrap.add_argument("--head-sha", help="CI family: head SHA (else from git HEAD)")
    wrap.add_argument("--run-id", help="CI family: run identity (else generated)")
    wrap.add_argument(
        "--bank", help="Teach family: Hindsight bank (else the leaf env contract)"
    )
    wrap.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(raw_argv)
    try:
        # The wrapped command's own arguments are not operator arguments:
        # they must never be scanned as credential flags.
        config = EventStreamConfig.from_env(
            argv=() if args.operation == "wrap" else raw_argv
        )
        if args.operation == "leaf":
            return _leaf(args.outbox, config)
        if args.operation == "wrap":
            return _wrap(
                args.command,
                args.outbox,
                args.job_id,
                args.family,
                config,
                pr=args.pr,
                repo=args.repo,
                branch=args.branch,
                head_sha=args.head_sha,
                run_id=args.run_id,
                bank=args.bank,
            )
        if args.operation == "tail":
            if not args.topic.startswith("persistent://omega/"):
                raise ValueError("tail topic must be a persistent omega topic")
            asyncio.run(_tail(args.topic, config))
        else:
            operation = (
                "dry-run"
                if args.operation == "apply" and args.dry_run
                else args.operation
            )
            _emit(asyncio.run(_admin_operation(operation, config)))
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        detail = str(redact_value(f"{type(exc).__name__}: {exc}"))
        sys.stderr.write(f"omega eventstream: {detail}\n")
        return 2
