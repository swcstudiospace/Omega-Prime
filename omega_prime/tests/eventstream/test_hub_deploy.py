"""Artifact tests over the Stage 2 hub, tunnel and leaf deployment units.

These tests read the unit files as data: they pin the agreement between the
units and ``topology.yaml`` (image digest, TLS listeners, stage), the
loopback-only exposure of both the hub and the tunnel forwards, and the
absence of site identifiers or secret-shaped values from every committed
deployment artifact.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOY = _REPO_ROOT / "deploy" / "eventstream"
_HUB = _DEPLOY / "omega-eventstream-hub.service"
_TUNNEL = _DEPLOY / "omega-eventstream-tunnel.service"
_LEAF = _DEPLOY / "omega-eventstream-leaf.service"
_ENV_EXAMPLE = _DEPLOY / "hub.env.example"
_TOPOLOGY = _REPO_ROOT / "omega_prime" / "eventstream" / "topology.yaml"

_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_JWT_SHAPE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
_PEM_SHAPE = re.compile(r"-----BEGIN [A-Z ]+-----")
_PUBLISH = re.compile(r"--publish\s+(\S+)")


def _topology() -> dict[str, Any]:
    loaded = yaml.safe_load(_TOPOLOGY.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _assert_no_site_identifiers_or_secrets(text: str, *, where: str) -> None:
    for address in _IPV4.findall(text):
        assert address == "127.0.0.1", f"{where}: non-loopback address {address}"
    assert not _JWT_SHAPE.search(text), f"{where}: JWT-shaped value present"
    assert not _PEM_SHAPE.search(text), f"{where}: PEM block present"
    assert "/home/" not in text, f"{where}: home path present"
    assert ".ssh/" not in text, f"{where}: ssh path present"
    assert "root@" not in text, f"{where}: literal ssh user present"


def test_topology_is_stage_2_with_unchanged_pins() -> None:
    topology = _topology()
    assert topology["metadata"]["stage"] == 2
    assert topology["metadata"]["brokerImage"].endswith(
        "@sha256:7222f3199a0b2418abde9ce0906862598415b19b494ae185db189938cfc43fd3"
    )
    assert topology["metadata"]["rollbackImage"].endswith(
        "@sha256:d404b4db9b809cd4e8b65fc2120a97dbc024c222fc2d53041d900c7d5a5f1f2d"
    )


def test_hub_unit_uses_the_pinned_image_and_loopback_tls_only() -> None:
    text = _HUB.read_text(encoding="utf-8")
    topology = _topology()
    digest = topology["metadata"]["brokerImage"].split("@", 1)[1]
    assert digest in text
    assert "apachepulsar/pulsar:5.0.0" in text
    publishes = _PUBLISH.findall(text)
    assert publishes == ["127.0.0.1:6651:6651", "127.0.0.1:8443:8443"]
    assert "Restart=on-failure" in text
    assert "/run/secrets/omega-pulsar:ro" in text
    assert "/pulsar/data" in text
    _assert_no_site_identifiers_or_secrets(text, where="hub unit")


def test_tunnel_unit_forwards_loopback_only_and_fails_closed() -> None:
    text = _TUNNEL.read_text(encoding="utf-8")
    assert "-R 127.0.0.1:16650:127.0.0.1:6651" in text
    assert "-R 127.0.0.1:6651:127.0.0.1:6651" in text
    assert "ExitOnForwardFailure=yes" in text
    assert "ServerAliveInterval=" in text
    assert "GatewayPorts" not in text
    assert "Restart=always" in text
    assert "${OMEGA_EVENTSTREAM_TUNNEL_TARGET}" in text
    _assert_no_site_identifiers_or_secrets(text, where="tunnel unit")


def test_leaf_unit_template_is_produce_only_shaped_and_restarting() -> None:
    text = _LEAF.read_text(encoding="utf-8")
    assert "Restart=on-failure" in text
    assert "User=omega-eventstream-leaf" in text
    assert "omega eventstream leaf" in text
    assert "EnvironmentFile=" in text
    _assert_no_site_identifiers_or_secrets(text, where="leaf unit")


def test_env_example_carries_names_only() -> None:
    for line in _ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, separator, value = stripped.partition("=")
        assert separator and value == "", f"env example line carries a value: {line}"
        assert re.fullmatch(r"OMEGA_EVENTSTREAM_[A-Z_]+", name), name
    text = _ENV_EXAMPLE.read_text(encoding="utf-8")
    _assert_no_site_identifiers_or_secrets(text, where="env example")


def test_no_timers_anywhere_in_the_deployment_surface() -> None:
    for path in (_HUB, _TUNNEL, _LEAF):
        text = path.read_text(encoding="utf-8")
        assert ".timer" not in path.name
        assert "OnCalendar" not in text
        assert "OnUnitActiveSec" not in text
    assert not list(_DEPLOY.glob("*.timer"))
