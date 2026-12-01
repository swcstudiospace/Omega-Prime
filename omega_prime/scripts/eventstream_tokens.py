"""Mint Omega eventstream role tokens (RS256 JWTs) from a protected key file.

Operator-run only. The private signing key is read exclusively from a
``*_FILE`` path validated the way ``config.py`` validates credential files
(regular file, mode 0600); signing is delegated to ``openssl`` so the key
never enters this process's memory or argv. Tokens are written to per-role
0600 files; no token or key material is ever printed.

Roles are exactly the identities declared in ``topology.yaml``: the tenant
administrator, the application roles, and the privileged infrastructure
identity the broker itself uses. Unknown roles are refused.

Rotation story (DESIGN section 4.2): a token lives at most
``MAX_TTL_SECONDS``; re-issue the file and clients re-read it on
``AuthenticationError`` / reconnect.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

_TOPOLOGY = (
    Path(__file__).resolve().parents[1] / "eventstream" / "topology.yaml"
)
DEFAULT_TTL_SECONDS = 31_536_000  # 365 days
MAX_TTL_SECONDS = 31_622_400  # 366 days; the documented rotation ceiling


class TokenHelperError(RuntimeError):
    """A safe-to-display minting failure (paths and reasons, never values)."""


def declared_roles() -> frozenset[str]:
    """Return every role identity ``topology.yaml`` declares."""
    loaded: Any = yaml.safe_load(_TOPOLOGY.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise TokenHelperError("topology.yaml is not a mapping")
    identity = loaded.get("identity")
    if not isinstance(identity, dict):
        raise TokenHelperError("topology.yaml identity section is missing")
    roles = {str(identity.get("administrator", ""))}
    for item in identity.get("applicationRoles") or []:
        if isinstance(item, dict) and item.get("name"):
            roles.add(str(item["name"]))
    infrastructure = identity.get("privilegedInfrastructureIdentity")
    if isinstance(infrastructure, dict) and infrastructure.get("name"):
        roles.add(str(infrastructure["name"]))
    roles.discard("")
    if not roles:
        raise TokenHelperError("topology.yaml declares no roles")
    return frozenset(roles)


def _validate_private_key_file(path: Path) -> Path:
    """Mirror config.py's credential-file validation: regular file, 0600."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        raise TokenHelperError("private key file is unavailable") from None
    try:
        info = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    if not stat.S_ISREG(info.st_mode):
        raise TokenHelperError("private key file must be a regular file")
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise TokenHelperError("private key file must have mode 0600")
    return path


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _sign(message: bytes, private_key: Path) -> bytes:
    """Sign with openssl so the key stays a file, never argv or memory here."""
    with subprocess.Popen(
        ["openssl", "dgst", "-sha256", "-sign", str(private_key)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        signature, _discarded_stderr = proc.communicate(message, timeout=15)
        if proc.returncode:
            raise TokenHelperError("could not sign the role token")
    return signature


def mint_token(
    role: str,
    private_key_file: Path,
    *,
    now: int | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
) -> bytes:
    """Return a signed RS256 JWT for ``role``; never logs or prints it."""
    if role not in declared_roles():
        raise TokenHelperError(f"unknown role: {role}")
    if (
        isinstance(ttl_seconds, bool)
        or not isinstance(ttl_seconds, int)
        or ttl_seconds <= 0
        or ttl_seconds > MAX_TTL_SECONDS
    ):
        raise TokenHelperError("token lifetime exceeds the documented rotation story")
    key = _validate_private_key_file(private_key_file)
    issued_at = int(time.time()) if now is None else now
    header = _b64(b'{"alg":"RS256","typ":"JWT"}')
    payload = _b64(
        json.dumps(
            {"sub": role, "iat": issued_at, "exp": issued_at + ttl_seconds},
            separators=(",", ":"),
        ).encode()
    )
    message = f"{header}.{payload}".encode()
    return f"{header}.{payload}.{_b64(_sign(message, key))}".encode()


def write_token_file(token: bytes, out: Path) -> Path:
    """Write ``token`` to ``out`` atomically with mode 0600."""
    out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(dir=out.parent, prefix=".token-")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(token)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, out)
        os.chmod(out, 0o600)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="eventstream_tokens")
    commands = parser.add_subparsers(dest="command", required=True)
    mint = commands.add_parser("mint", help="Mint one role token to a 0600 file")
    mint.add_argument("--role", required=True)
    mint.add_argument("--private-key-file", required=True, type=Path)
    mint.add_argument("--out", required=True, type=Path)
    mint.add_argument("--ttl-seconds", type=int, default=DEFAULT_TTL_SECONDS)
    commands.add_parser("roles", help="List the roles topology.yaml declares")
    args = parser.parse_args(argv)
    try:
        if args.command == "roles":
            for role in sorted(declared_roles()):
                sys.stdout.write(f"{role}\n")
            return 0
        token = mint_token(
            args.role,
            args.private_key_file,
            ttl_seconds=args.ttl_seconds,
        )
        write_token_file(token, args.out)
        sys.stdout.write(f"minted role {args.role} -> {args.out}\n")
        return 0
    except TokenHelperError as exc:
        sys.stderr.write(f"eventstream_tokens: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
