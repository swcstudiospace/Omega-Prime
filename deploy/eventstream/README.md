# omega-eventstream Stage 2 — hub, tunnel and leaf runbook

This is the operator-facing install and operate document for the three
Stage 2 units in this directory:

| Unit | Runs on | Purpose |
| --- | --- | --- |
| `omega-eventstream-hub.service` | this box | Pulsar standalone hub (pinned image, podman) |
| `omega-eventstream-tunnel.service` | this box | box-initiated `ssh -R` tunnel to the VPS |
| `omega-eventstream-leaf.service` | the VPS | produce-only publisher daemon |

Names and paths only — this document contains no network addresses and
no secret values, and neither may the files it creates, beyond the 0600
credential files themselves.

## Shape

The hub serves **TLS only**, per the shipped `deploy/pulsar/` configs:
TLS service and TLS admin listeners inside the container, published on
the box's loopback only, JWT (RS256) auth on, authorization on. The
tunnel carries the leaf's TLS sessions loopback-to-loopback inside SSH.
Two forwards are held open:

- the leaf's configured endpoint port → the hub TLS port (the leaf's
  service URL points at its local end of this forward);
- the hub's advertised TLS port → the hub TLS port. Broker lookup
  redirects clients to the advertised address; this companion forward
  makes that redirect land on the hub from the VPS side.

While the tunnel is down, leaf events wait in the leaf's SQLite outbox
and drain on reconnect — broker dedup by outbox sequence id makes the
drain exactly-once in effect. Nothing in this deployment polls or runs
on a schedule; liveness is SSH transport keepalives, and the relay is
woken by outbox inserts and client connected callbacks.

## Prerequisites (this box)

- podman, openssl, and this repository checked out.
- The pinned broker image pulled by digest (the digest is
  `metadata.brokerImage` in `omega_prime/eventstream/topology.yaml`):

```bash
podman pull docker.io/apachepulsar/pulsar:5.0.0@sha256:<digest-from-topology.yaml>
```

## 1. Hub install (this box)

All state lives under `~/.omega-prime/` on the box: `pulsar/data` (the
broker volume), `pulsar/conf` (generated runtime configs),
`pulsar/secrets` (credential files, mode 0700 directory / 0600 files).

### 1a. Signing keypair and tokens (operator decision 2)

The RS256 keypair is generated on this box; the private key never
leaves it. The broker receives the public key only (DER form).

```bash
install -d -m 0700 ~/.omega-prime/pulsar/secrets
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 \
  -out ~/.omega-prime/pulsar/secrets/jwt-private.pem
chmod 0600 ~/.omega-prime/pulsar/secrets/jwt-private.pem
openssl rsa -in ~/.omega-prime/pulsar/secrets/jwt-private.pem \
  -pubout -outform DER -out ~/.omega-prime/pulsar/secrets/token-public.der
```

Mint one token file per role with the operator helper (it refuses
unknown roles and non-0600 key files, and never prints a token):

```bash
for role in omega-admin omega-box omega-audit omega-vps-leaf \
            omega-ingress omega-dashboard omega-functions omega-broker-internal; do
  python3 omega_prime/scripts/eventstream_tokens.py mint \
    --role "$role" \
    --private-key-file ~/.omega-prime/pulsar/secrets/jwt-private.pem \
    --out ~/.omega-prime/pulsar/secrets/"$role".token
done
cp ~/.omega-prime/pulsar/secrets/omega-broker-internal.token \
   ~/.omega-prime/pulsar/secrets/broker-internal.token
```

### 1b. TLS CA and hub certificate

A local CA signs the hub's certificate (SAN: the loopback address and
`localhost`, which is what every client dials). The CA certificate is
not a secret and is the file leaf/box clients configure as their TLS
trust file; the CA key stays on this box at 0600.

```bash
cd ~/.omega-prime/pulsar/secrets
openssl req -x509 -newkey rsa:2048 -keyout ca.key -out ca.crt \
  -days 365 -nodes -subj "/CN=omega-eventstream-ca"
chmod 0600 ca.key
openssl genpkey -algorithm RSA -out tls.key
openssl req -new -key tls.key -out tls.csr -subj "/CN=localhost"
printf 'subjectAltName=IP:127.0.0.1,DNS:localhost\n' > tls-ext.cnf
openssl x509 -req -in tls.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out tls.crt -days 365 -extfile tls-ext.cnf
chmod 0600 tls.key
```

### 1c. Runtime configs (layered, never hand-edited)

The repo files in `deploy/pulsar/` are sparse overrides. Layer them
key-by-key over the pinned image's stock configs — appending would
duplicate keys and silently change semantics:

```bash
install -d ~/.omega-prime/pulsar/conf ~/.omega-prime/pulsar/data
podman run --rm --entrypoint /bin/cp \
  --volume ~/.omega-prime/pulsar/conf:/out \
  docker.io/apachepulsar/pulsar:5.0.0@sha256:<digest-from-topology.yaml> \
  -r /pulsar/conf/. /out/
python3 - <<'EOF'
# Layer deploy/pulsar overrides over the extracted stock configs, using
# the same merge the CI helper ships (later sources win, each key once).
import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location(
    "eventstream_it", "omega_prime/scripts/eventstream_it.py")
helper = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = helper
spec.loader.exec_module(helper)
conf = pathlib.Path.home() / ".omega-prime" / "pulsar" / "conf"
repo = pathlib.Path("deploy/pulsar")
hub_layer = "advertisedAddress=127.0.0.1\n"
for name, layers in (
    ("standalone.conf", ["standalone.conf", hub_layer]),
    ("bookkeeper.conf", ["bookkeeper.conf"]),
):
    texts = [
        (repo / layer).read_text() if layer.endswith(".conf") else layer
        for layer in layers
    ]
    target = conf / name
    target.write_text(helper._merge_properties(target.read_text(), texts))
(conf / "functions_worker.yml").write_bytes(
    (repo / "functions_worker.yml").read_bytes())
EOF
```

The layered configs reference the secrets by the fixed in-container
paths `/run/secrets/omega-pulsar/{token-public.der,
broker-internal.token, tls.crt, tls.key, ca.crt}` — the unit mounts the
secrets directory there, so keep the file names from 1a/1b exactly.

### 1d. Env file and unit

Create `/etc/omega-eventstream/hub.env` (mode 0600) from
`hub.env.example` with the hub section's directory paths filled in
(data, conf and secrets directories from above). Then:

```bash
install -m 0644 deploy/eventstream/omega-eventstream-hub.service \
  /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now omega-eventstream-hub.service
systemctl status omega-eventstream-hub.service
```

### 1e. Apply the topology and check status

Operator commands read the shared client settings (service URL, admin
URL, token file, TLS CA file) from the environment — see the client
section of `hub.env.example`; use the `omega-admin` token file:

```bash
omega eventstream apply
omega eventstream status
```

`apply` reconciles `topology.yaml` (now stage 2) against the hub:
tenant, namespaces, topics, and the per-role ACLs the leaf's produce-
only scope depends on.

## 2. Tunnel install (this box)

The destination is an alias in the operator's ssh configuration for the
existing Tailscale SSH connection to the VPS; the alias and its key stay
outside the repo. One requirement on the VPS sshd: remote forwarding
must be permitted for the tailnet-facing listener (`AllowTcpForwarding`
covers remote forwards). If it is not, back up the sshd config first
(timestamped copy), make the minimal additive change, and verify with
`sshd -t` before reloading.

```bash
install -d -m 0700 /etc/omega-eventstream
# /etc/omega-eventstream/tunnel.env (mode 0600) contains exactly:
#   OMEGA_EVENTSTREAM_TUNNEL_TARGET=<ssh-config-alias>
install -m 0644 deploy/eventstream/omega-eventstream-tunnel.service \
  /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now omega-eventstream-tunnel.service
```

Verify from the VPS: the leaf endpoint port and the hub TLS port both
accept loopback connections on the VPS side, and nothing else was
bound (`ss -ltnp` shows loopback binds only).

## 3. Leaf install (VPS)

### 3a. Account (operator decision 3)

```bash
useradd --system --no-create-home --shell /usr/sbin/nologin \
  omega-eventstream-leaf
usermod --append --groups systemd-journal omega-eventstream-leaf
install -d -o omega-eventstream-leaf -g omega-eventstream-leaf \
  /var/lib/omega-eventstream-leaf
install -d -m 0750 /etc/omega-eventstream
```

### 3b. Package

Install the omega-prime package (this branch or a release containing
the leaf) into a virtualenv at `/opt/omega-prime` so its `omega` entry
point exists at the path the unit uses, with the `eventstream` extra:

```bash
python3 -m venv /opt/omega-prime
/opt/omega-prime/bin/pip install 'omega-prime[eventstream]'   # or from a checkout
```

### 3c. Credential delivery and env file

From this box, deliver exactly two files over the existing SSH channel,
each landing at mode 0600 owned by the leaf account: the leaf's token
(`omega-vps-leaf.token` from the hub secrets directory) and the hub CA
certificate (`ca.crt`). No other credential crosses to the VPS; in
particular the JWT private key never leaves this box.

Create `/etc/omega-eventstream/leaf.env` (mode 0600) from the client and
leaf sections of `hub.env.example`: the service URL is the leaf's
tunnel endpoint (`pulsar+ssl://` on the forwarded port), the token and
CA entries are the delivered files' paths, and the outbox path is
`/var/lib/omega-eventstream-leaf/outbox.sqlite3`.

### 3d. Unit

```bash
install -m 0644 deploy/eventstream/omega-eventstream-leaf.service \
  /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now omega-eventstream-leaf.service
systemctl status omega-eventstream-leaf.service
```

## 4. Live smoke

On the VPS, wrap a harmless command; on this box, read it back:

```bash
# VPS (any shell that can write the leaf outbox — run as the leaf account
# or point --outbox at the leaf's database):
omega eventstream wrap -- /bin/true

# this box (operator client settings, omega-box token):
omega eventstream tail persistent://omega/job/lifecycle
```

The queued → started → succeeded events for the wrapped job appear on
the tail. Ctrl-C stops the tail; it is a non-durable reader.

## 5. Outage behaviour

- Tunnel down: the leaf daemon stays up; wrapped jobs keep appending to
  the outbox (depth grows, bounded by the outbox capacity in the
  library config). On reconnect the relay drains in sequence order;
  broker dedup by outbox sequence id prevents duplicate effects.
- Hub down: same buffering on the leaf; on the box, nothing is lost —
  the hub volume persists across unit restarts.
- A leaf token used outside its ACL (consume anything, or produce
  outside `auth`, `job`, `memory`, `sdlc/ci`) is refused by the broker;
  the daemon records the relay failure and keeps running.

## 6. Backup (on demand only — no schedule)

Backups are an operator-run step, taken before upgrades or rollback
drills and on request. There is deliberately no timer or cron entry for
this (the phase bans timers); any automated cadence is a Phase 108 ops
decision.

```bash
systemctl stop omega-eventstream-hub.service
tar -C ~/.omega-prime/pulsar -czf "pulsar-data-$(date +%Y%m%d%H%M%S).tar.gz" data
systemctl start omega-eventstream-hub.service
```

## 7. Token rotation

Tokens carry at most a one-year lifetime (the mint helper refuses
longer). To rotate: re-run the mint loop in 1a (files are replaced
atomically), deliver the leaf's new token file as in 3c, and restart
the affected units; clients re-read their token file on
`AuthenticationError` / reconnect (DESIGN section 4.2). To revoke:
re-issue every other role, restart the hub with a fresh keypair
(1a from the top), and the old tokens stop verifying.

## 8. If the box was rebuilt

This box's system layer (installed packages, systemd units) does not
survive a VM rebuild; `~/.omega-prime/` and this repository do. After a
rebuild: reinstall podman, re-pull the pinned image, and re-run
sections 1–2 from the top — the secrets, configs and data under
`~/.omega-prime/pulsar/` are reused as-is, so no key or token changes
are needed.
