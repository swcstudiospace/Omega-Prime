"""Unit tests for the operator-run eventstream token mint helper."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_HELPER = (
    Path(__file__).resolve().parents[2] / "scripts" / "eventstream_tokens.py"
)

EXPECTED_ROLES = {
    "omega-admin",
    "omega-box",
    "omega-audit",
    "omega-vps-leaf",
    "omega-ingress",
    "omega-dashboard",
    "omega-functions",
    "omega-broker-internal",
}


@pytest.fixture(scope="module")
def helper() -> Any:
    spec = importlib.util.spec_from_file_location("eventstream_tokens", _HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def keypair(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    directory = tmp_path_factory.mktemp("eventstream-tokens")
    private = directory / "jwt-private.pem"
    public = directory / "jwt-public.pem"
    subprocess.run(
        [
            "openssl",
            "genpkey",
            "-algorithm",
            "RSA",
            "-pkeyopt",
            "rsa_keygen_bits:2048",
            "-out",
            str(private),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["openssl", "rsa", "-in", str(private), "-pubout", "-out", str(public)],
        check=True,
        capture_output=True,
    )
    private.chmod(0o600)
    return private, public


def _decode(segment: str) -> dict[str, Any]:
    padded = segment + "=" * (-len(segment) % 4)
    decoded: dict[str, Any] = json.loads(base64.urlsafe_b64decode(padded))
    return decoded


def _verify_signature(token: bytes, public: Path) -> dict[str, Any]:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    header_b64, payload_b64, signature_b64 = token.decode().split(".")
    public_key = serialization.load_pem_public_key(public.read_bytes())
    signature = base64.urlsafe_b64decode(
        signature_b64 + "=" * (-len(signature_b64) % 4)
    )
    try:
        public_key.verify(  # type: ignore[attr-defined]
            signature,
            f"{header_b64}.{payload_b64}".encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except InvalidSignature as exc:
        raise AssertionError("minted token signature does not verify") from exc
    return _decode(payload_b64)


def test_declared_roles_match_topology(helper: Any) -> None:
    assert helper.declared_roles() == EXPECTED_ROLES


@pytest.mark.parametrize("role", sorted(EXPECTED_ROLES))
def test_mint_every_role_verifies(
    helper: Any, keypair: tuple[Path, Path], role: str
) -> None:
    private, public = keypair
    token = helper.mint_token(role, private, now=1_700_000_000, ttl_seconds=3600)
    header_b64 = token.decode().split(".")[0]
    assert _decode(header_b64) == {"alg": "RS256", "typ": "JWT"}
    payload = _verify_signature(token, public)
    assert payload["sub"] == role
    assert payload["iat"] == 1_700_000_000
    assert payload["exp"] - payload["iat"] == 3600


def test_mint_refuses_unknown_role(helper: Any, keypair: tuple[Path, Path]) -> None:
    private, _public = keypair
    with pytest.raises(helper.TokenHelperError, match="unknown role"):
        helper.mint_token("omega-root", private)


def test_mint_refuses_group_readable_key(
    helper: Any, keypair: tuple[Path, Path], tmp_path: Path
) -> None:
    private, _public = keypair
    lax = tmp_path / "lax.pem"
    lax.write_bytes(private.read_bytes())
    lax.chmod(0o644)
    with pytest.raises(helper.TokenHelperError, match="0600"):
        helper.mint_token("omega-admin", lax)


def test_mint_refuses_missing_key(helper: Any, tmp_path: Path) -> None:
    with pytest.raises(helper.TokenHelperError, match="unavailable"):
        helper.mint_token("omega-admin", tmp_path / "absent.pem")


def test_mint_refuses_excessive_ttl(helper: Any, keypair: tuple[Path, Path]) -> None:
    private, _public = keypair
    with pytest.raises(helper.TokenHelperError, match="rotation"):
        helper.mint_token(
            "omega-admin", private, ttl_seconds=helper.MAX_TTL_SECONDS + 1
        )


def test_main_writes_0600_file_and_never_prints_the_token(
    helper: Any,
    keypair: tuple[Path, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    private, public = keypair
    out = tmp_path / "tokens" / "omega-vps-leaf.token"
    assert (
        helper.main(
            [
                "mint",
                "--role",
                "omega-vps-leaf",
                "--private-key-file",
                str(private),
                "--out",
                str(out),
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    token = out.read_bytes()
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    assert token.decode() not in captured.out
    assert token.decode() not in captured.err
    assert _verify_signature(token, public)["sub"] == "omega-vps-leaf"


def test_main_refusal_exit_code_and_no_stdout_token(
    helper: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        helper.main(
            [
                "mint",
                "--role",
                "omega-nope",
                "--private-key-file",
                str(tmp_path / "absent.pem"),
                "--out",
                str(tmp_path / "out.token"),
            ]
        )
        == 2
    )
    captured = capsys.readouterr()
    assert "eyJ" not in captured.out
