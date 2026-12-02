"""End-to-end proof: leaf -> forwarded port -> hub -> box consumer.

The hub is the digest-pinned Pulsar image run by podman with the repo
configs layered over stock (the same layering the CI helper performs),
JWT auth on, TLS listeners on loopback. The tunnel leg is a real TCP
forward created by the fixture — not a mocked transport: the leaf is
configured with the forwarded port as its service URL, exactly as on the
VPS. Broker lookup redirects clients to the advertised address (the
hub's own TLS port), which is why the production tunnel unit carries a
redirect-companion forward; on this single host the advertised port is
the broker itself, so the redirect lands directly.

The suite owns its broker and credentials (throwaway keys in a tmp dir)
and removes the container afterwards. It skips when podman or the pinned
image is unavailable locally; it never pulls the image itself.
"""

from __future__ import annotations

import asyncio
import importlib.util
import ssl
import subprocess
import sys
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

pytestmark = [pytest.mark.eventstream_integration, pytest.mark.asyncio]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_IMAGE = (
    "docker.io/apachepulsar/pulsar:5.0.0"
    "@sha256:7222f3199a0b2418abde9ce0906862598415b19b494ae185db189938cfc43fd3"
)
_HUB_TLS_PORT = 16651
_HUB_ADMIN_PORT = 18443
_LEAF_ENTRY_PORT = 16650
_JOB_TOPIC = "persistent://omega/job/lifecycle"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=check, capture_output=True, text=True)


def _podman_ready() -> bool:
    try:
        if subprocess.run(["podman", "--version"], capture_output=True).returncode:
            return False
        probe = subprocess.run(
            ["podman", "image", "exists", _IMAGE], capture_output=True
        )
    except FileNotFoundError:
        return False
    return probe.returncode == 0


def _openssl(*args: str) -> None:
    _run("openssl", *args)


def _make_credentials(root: Path) -> dict[str, Path]:
    """Throwaway JWT keypair, TLS CA/server cert and per-role tokens."""
    tokens = _load_module(
        "eventstream_tokens_it",
        _REPO_ROOT / "omega_prime" / "scripts" / "eventstream_tokens.py",
    )
    secrets = root / "secrets"
    secrets.mkdir(mode=0o700)
    jwt_private = secrets / "jwt-private.pem"
    _openssl(
        "genpkey",
        "-algorithm",
        "RSA",
        "-pkeyopt",
        "rsa_keygen_bits:2048",
        "-out",
        str(jwt_private),
    )
    jwt_private.chmod(0o600)
    _openssl(
        "rsa",
        "-in",
        str(jwt_private),
        "-pubout",
        "-outform",
        "DER",
        "-out",
        str(secrets / "token-public.der"),
    )
    ca_key, ca_crt = secrets / "ca.key", secrets / "ca.crt"
    _openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-keyout",
        str(ca_key),
        "-out",
        str(ca_crt),
        "-days",
        "2",
        "-nodes",
        "-subj",
        "/CN=omega-es106-it-ca",
    )
    tls_key, tls_csr, tls_crt = (
        secrets / "tls.key",
        secrets / "tls.csr",
        secrets / "tls.crt",
    )
    _openssl("genpkey", "-algorithm", "RSA", "-out", str(tls_key))
    _openssl(
        "req",
        "-new",
        "-key",
        str(tls_key),
        "-out",
        str(tls_csr),
        "-subj",
        "/CN=localhost",
    )
    ext = root / "server-ext.cnf"
    ext.write_text("subjectAltName=IP:127.0.0.1,DNS:localhost\n", encoding="utf-8")
    _openssl(
        "x509",
        "-req",
        "-in",
        str(tls_csr),
        "-CA",
        str(ca_crt),
        "-CAkey",
        str(ca_key),
        "-CAcreateserial",
        "-out",
        str(tls_crt),
        "-days",
        "2",
        "-extfile",
        str(ext),
    )
    paths = {"ca": ca_crt, "secrets_dir": secrets}
    for role in ("omega-admin", "omega-box", "omega-vps-leaf", "omega-broker-internal"):
        out = secrets / f"{role}.token"
        token = tokens.mint_token(role, jwt_private, ttl_seconds=3600)
        tokens.write_token_file(token, out)
        paths[role] = out
    # deploy/pulsar/standalone.conf points the broker's own client auth at
    # broker-internal.token; without that copy the standalone bootstrap
    # cannot authenticate and never creates the cluster/tenant metadata.
    internal = secrets / "broker-internal.token"
    tokens.write_token_file(
        tokens.mint_token("omega-broker-internal", jwt_private, ttl_seconds=3600),
        internal,
    )
    paths["broker-internal"] = internal
    return paths


def _layered_conf(root: Path) -> Path:
    """Image stock configs merged with the repo overrides (CI layering)."""
    helper = _load_module(
        "eventstream_it_it",
        _REPO_ROOT / "omega_prime" / "scripts" / "eventstream_it.py",
    )
    stock_dir = root / "stock"
    stock_dir.mkdir()
    _run(
        "podman",
        "run",
        "--rm",
        "--entrypoint",
        "/bin/cp",
        "--volume",
        f"{stock_dir}:/out",
        _IMAGE,
        "-r",
        "/pulsar/conf/.",
        "/out/",
    )
    conf_dir = root / "conf"
    conf_dir.mkdir()
    repo = _REPO_ROOT / "deploy" / "pulsar"
    hub_overrides = (
        "advertisedAddress=127.0.0.1\n"
        f"brokerServicePortTls={_HUB_TLS_PORT}\n"
        f"webServicePortTls={_HUB_ADMIN_PORT}\n"
    )
    standalone = helper._merge_properties(
        (stock_dir / "standalone.conf").read_text(encoding="utf-8"),
        [
            (repo / "standalone.conf").read_text(encoding="utf-8"),
            hub_overrides,
        ],
    )
    (conf_dir / "standalone.conf").write_text(standalone, encoding="utf-8")
    bookkeeper = helper._merge_properties(
        (stock_dir / "bookkeeper.conf").read_text(encoding="utf-8"),
        [(repo / "bookkeeper.conf").read_text(encoding="utf-8")],
    )
    (conf_dir / "bookkeeper.conf").write_text(bookkeeper, encoding="utf-8")
    (conf_dir / "functions_worker.yml").write_bytes(
        (repo / "functions_worker.yml").read_bytes()
    )
    for stock_file in stock_dir.iterdir():
        target = conf_dir / stock_file.name
        if stock_file.is_file() and not target.exists():
            target.write_bytes(stock_file.read_bytes())
    return conf_dir


def _wait_for_admin(admin_url: str, ca: Path, token: Path) -> None:
    import time

    context = ssl.create_default_context(cafile=str(ca))
    end = time.monotonic() + 240
    while time.monotonic() < end:
        request = urllib.request.Request(
            f"{admin_url}/admin/v2/clusters",
            headers={"Authorization": f"Bearer {token.read_text().strip()}"},
        )
        try:
            with urllib.request.urlopen(request, context=context, timeout=5) as resp:
                if resp.status == 200:
                    import json

                    # The list endpoint answers 200 before the standalone
                    # cluster metadata exists; tenant creation 412s until
                    # it does, so readiness means the cluster is present.
                    if "standalone" in json.loads(resp.read()):
                        return
        except Exception:
            pass
        time.sleep(2)
    raise TimeoutError("hub admin API did not become ready")


class _TcpForward:
    """A real loopback TCP forward: the tunnel stand-in the fixture owns."""

    def __init__(self, listen_port: int, target_port: int) -> None:
        self._listen_port = listen_port
        self._target_port = target_port
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle, "127.0.0.1", self._listen_port
        )

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._writers.add(writer)
        try:
            target_reader, target_writer = await asyncio.open_connection(
                "127.0.0.1", self._target_port
            )
            self._writers.add(target_writer)

            async def pump(
                src: asyncio.StreamReader, dst: asyncio.StreamWriter
            ) -> None:
                try:
                    while chunk := await src.read(65536):
                        dst.write(chunk)
                        await dst.drain()
                except (ConnectionError, asyncio.CancelledError):
                    pass
                finally:
                    dst.close()

            await asyncio.gather(
                pump(reader, target_writer), pump(target_reader, writer)
            )
        except ConnectionError:
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        for writer in list(self._writers):
            writer.close()
        self._writers.clear()


@pytest.fixture(scope="session")
def hub(tmp_path_factory: pytest.TempPathFactory) -> Any:
    if not _podman_ready():
        pytest.skip(
            "pinned Pulsar image is not present locally "
            "(podman pull is an operator/install action)"
        )
    root = tmp_path_factory.mktemp("es106-hub")
    credentials = _make_credentials(root)
    conf_dir = _layered_conf(root)
    name = f"omega-es106-it-{uuid.uuid4().hex[:8]}"
    _run("podman", "rm", "--force", "--ignore", name, check=False)
    _run(
        "podman",
        "run",
        "--detach",
        "--name",
        name,
        "--publish",
        f"127.0.0.1:{_HUB_TLS_PORT}:{_HUB_TLS_PORT}",
        "--publish",
        f"127.0.0.1:{_HUB_ADMIN_PORT}:{_HUB_ADMIN_PORT}",
        "--volume",
        f"{conf_dir}:/pulsar/conf:ro",
        "--volume",
        f"{credentials['secrets_dir']}:/run/secrets/omega-pulsar:ro",
        _IMAGE,
        "bin/pulsar",
        "standalone",
        "--no-functions-worker",
        "--config",
        "/pulsar/conf/standalone.conf",
    )
    try:
        admin_url = f"https://127.0.0.1:{_HUB_ADMIN_PORT}"
        _wait_for_admin(admin_url, credentials["ca"], credentials["omega-admin"])
        yield {
            "admin_url": admin_url,
            "service_url": f"pulsar+ssl://127.0.0.1:{_HUB_TLS_PORT}",
            "leaf_url": f"pulsar+ssl://127.0.0.1:{_LEAF_ENTRY_PORT}",
            "credentials": credentials,
            "root": root,
        }
    finally:
        _run("podman", "rm", "--force", "--ignore", name, check=False)


def _config(url: str, credentials: dict[str, Path], role: str) -> Any:
    from omega_prime.eventstream.config import EventStreamConfig

    return EventStreamConfig(
        broker_url=url,
        admin_url=f"https://127.0.0.1:{_HUB_ADMIN_PORT}",
        tls_ca_file=credentials["ca"],
        token_file=credentials[role],
    )


@pytest_asyncio.fixture
async def applied(hub: dict[str, Any]) -> dict[str, Any]:
    from omega_prime.eventstream.admin import PulsarAdminPort

    admin = PulsarAdminPort()
    try:
        await admin.configure(
            _config(hub["service_url"], hub["credentials"], "omega-admin")
        )
        await admin.reconcile(dry_run=False, functions=False)
    finally:
        await admin.close()
    return hub


async def _receive(subscriber: Any, *, timeout: float = 30.0) -> Any:
    return await asyncio.wait_for(subscriber.receive(), timeout=timeout)


async def _expect_quiet(subscriber: Any, *, timeout: float = 2.0) -> None:
    task = asyncio.create_task(_receive(subscriber, timeout=timeout + 30.0))
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if done:
        task.result()
        raise AssertionError("duplicate or unexpected delivery arrived")
    task.cancel()


def _leaf_daemon(hub: dict[str, Any], outbox_path: Path, producer_name: str) -> Any:
    from omega_prime.eventstream.leaf.daemon import LeafDaemon

    return LeafDaemon(
        _config(hub["leaf_url"], hub["credentials"], "omega-vps-leaf"),
        outbox_path,
        producer_name=producer_name,
    )


def _wrap(outbox_path: Path, job_id: str, producer_name: str) -> int:
    from omega_prime.eventstream.config import EventStreamConfig
    from omega_prime.eventstream.leaf.wrapper import run_wrapped_job
    from omega_prime.eventstream.outbox import SQLiteOutbox

    outbox = SQLiteOutbox(
        outbox_path,
        producer_name=producer_name,
        config=EventStreamConfig(),
    )
    return run_wrapped_job(["/bin/sh", "-c", "exit 0"], outbox=outbox, job_id=job_id)


def _producer_name() -> str:
    """A per-test producer identity for the leaf daemon and wrapper.

    The hub is session-scoped and broker deduplication is enabled, keyed
    by (producer name, sequence id). Each test uses a fresh outbox whose
    sequence ids restart at zero, so sharing the production producer
    name across tests would make the broker silently drop every later
    test's events as duplicates of the first test's. Production pairs
    one persistent outbox with one producer identity; the tests mirror
    that pairing with a unique identity per fresh outbox.
    """
    from omega_prime.eventstream.leaf import LEAF_PRODUCER_NAME

    return f"{LEAF_PRODUCER_NAME}-{uuid.uuid4().hex[:8]}"


async def test_leaf_events_cross_the_forward_to_a_box_consumer(
    applied: dict[str, Any], tmp_path: Path
) -> None:
    from omega_prime.eventstream.adapters.pulsar import PulsarEventBus

    hub = applied
    forward = _TcpForward(_LEAF_ENTRY_PORT, _HUB_TLS_PORT)
    await forward.start()
    outbox_path = tmp_path / "leaf-outbox.sqlite3"
    producer_name = _producer_name()
    daemon = _leaf_daemon(hub, outbox_path, producer_name)
    daemon_task = asyncio.create_task(daemon.run())
    box_bus = PulsarEventBus(
        _config(hub["service_url"], hub["credentials"], "omega-box")
    )
    subscriber = await box_bus.subscribe(
        _JOB_TOPIC,
        f"it-leaf-consumer-{uuid.uuid4().hex[:8]}",
        subscription_type="Key_Shared",
        initial_position="Earliest",
    )
    try:
        job_id = f"it-job-{uuid.uuid4().hex[:8]}"
        assert await asyncio.to_thread(_wrap, outbox_path, job_id, producer_name) == 0
        received = [await _receive(subscriber) for _ in range(3)]
        assert [item.event.type for item in received] == [
            "omega.job.queued",
            "omega.job.started",
            "omega.job.succeeded",
        ]
        assert all(item.key == job_id for item in received)
        for item in received:
            await item.acknowledge()
        daemon.request_stop()
        assert await asyncio.wait_for(daemon_task, timeout=30.0) == 0
    finally:
        if not daemon_task.done():
            daemon.request_stop()
            await asyncio.wait_for(daemon_task, timeout=30.0)
        await subscriber.close()
        await box_bus.close()
        await forward.stop()


async def test_outage_buffers_in_the_outbox_and_drains_exactly_once(
    applied: dict[str, Any], tmp_path: Path
) -> None:
    from omega_prime.eventstream.adapters.pulsar import PulsarEventBus
    from omega_prime.eventstream.leaf import LEAF_PRODUCER_NAME
    from omega_prime.eventstream.outbox import SQLiteOutbox

    hub = applied
    forward = _TcpForward(_LEAF_ENTRY_PORT, _HUB_TLS_PORT)
    await forward.start()
    outbox_path = tmp_path / "leaf-outbox.sqlite3"
    producer_name = _producer_name()
    daemon = _leaf_daemon(hub, outbox_path, producer_name)
    daemon_task = asyncio.create_task(daemon.run())
    box_bus = PulsarEventBus(
        _config(hub["service_url"], hub["credentials"], "omega-box")
    )
    subscriber = await box_bus.subscribe(
        _JOB_TOPIC,
        f"it-leaf-outage-{uuid.uuid4().hex[:8]}",
        subscription_type="Key_Shared",
        # Latest, not Earliest: the hub is session-scoped and the topic is
        # shared with the delivery test, whose retained events an Earliest
        # subscription would replay into this test's assertions. The
        # subscription is created before the wrap, so Latest still sees
        # every event this test produces.
        initial_position="Latest",
    )
    try:
        await forward.stop()
        job_id = f"it-job-{uuid.uuid4().hex[:8]}"
        assert await asyncio.to_thread(_wrap, outbox_path, job_id, producer_name) == 0
        probe = SQLiteOutbox(
            outbox_path,
            producer_name=LEAF_PRODUCER_NAME,
            config=_config(hub["leaf_url"], hub["credentials"], "omega-vps-leaf"),
        )
        pending = await probe.pending()
        assert len(pending) == 3
        assert not daemon_task.done(), "daemon must survive the outage"

        await forward.start()
        # Recovery drain is asynchronous: the relay's first pass can
        # spend a full pulsar-client operation timeout (30s) failing
        # against the dead forward before its back-off retry publishes,
        # and in a shared-broker run the retry's producer creation can
        # take longer still. Wait for the drain itself — the behaviour
        # under test — instead of racing it against the receive window.
        for _ in range(180):
            if not await probe.pending():
                break
            await asyncio.sleep(1)
        assert not await probe.pending(), (
            "outbox did not drain after the forward returned"
        )
        # A 90s window, not _receive's 30s default: the relay's first
        # pass spends one full pulsar-client operation timeout (30s,
        # the client default; the adapter exposes no knob) failing to
        # create its producer against the dead forward before the
        # back-off retry drains, so recovery can legitimately take
        # longer than 30s to become visible here.
        received = [await _receive(subscriber, timeout=90.0) for _ in range(3)]
        assert [item.event.type for item in received] == [
            "omega.job.queued",
            "omega.job.started",
            "omega.job.succeeded",
        ]
        assert {item.event.id for item in received} == {
            record.event_id for record in pending
        }
        for item in received:
            await item.acknowledge()
        await _expect_quiet(subscriber)
        daemon.request_stop()
        assert await asyncio.wait_for(daemon_task, timeout=30.0) == 0
    finally:
        if not daemon_task.done():
            daemon.request_stop()
            await asyncio.wait_for(daemon_task, timeout=30.0)
        await subscriber.close()
        await box_bus.close()
        await forward.stop()


async def test_leaf_token_cannot_consume_or_produce_out_of_scope(
    applied: dict[str, Any],
) -> None:
    from omega_prime.eventstream.adapters.pulsar import (
        PulsarAdapterError,
        PulsarEventBus,
    )
    from omega_prime.eventstream.envelope import CloudEvent, PublishRequest
    from omega_prime.eventstream.taxonomy import EVENT_TYPES, derive_key

    hub = applied
    leaf_bus = PulsarEventBus(
        _config(hub["service_url"], hub["credentials"], "omega-vps-leaf")
    )
    try:
        with pytest.raises(PulsarAdapterError):
            await leaf_bus.subscribe(
                _JOB_TOPIC,
                f"it-leaf-denied-{uuid.uuid4().hex[:8]}",
                subscription_type="Shared",
                initial_position="Earliest",
            )
        event_type = EVENT_TYPES["omega.sdlc.pr.opened"]
        event = CloudEvent.model_validate(
            {
                "specversion": "1.0",
                "id": uuid.uuid4().hex,
                "source": "urn:omega:eventstream-integration",
                "type": event_type.type,
                "datacontenttype": "application/json",
                "dataschema": event_type.schema_ref,
                "data": {
                    "repo": "example/project",
                    "number": 7,
                    "head_sha": "abc123",
                    "actor": "integration",
                    "title": "ACL probe",
                    "base_ref": "main",
                },
            }
        )
        request = PublishRequest(
            event=event,
            topic=event_type.topic,
            key=derive_key(event.type, event.data),
            sequence_id=0,
            producer_name="omega-eventstream-leaf",
        )
        with pytest.raises(PulsarAdapterError):
            await leaf_bus.publish(request)
    finally:
        await leaf_bus.close()
