---
phase: 106-event-stream-hub-and-leaf
plan: '01'
subsystem: eventstream
tags: [python, pulsar, systemd, podman, jwt, leaf, tunnel]
requires:
  - phase: 105-event-stream-core-library
    provides: [ports, outbox, pulsar adapter, admin reconcile, cli, taxonomy, topology.yaml]
provides:
  - hub, tunnel and leaf systemd units under deploy/eventstream/ with artifact tests
  - topology.yaml at stage 2
  - operator-run RS256 token mint helper (omega_prime/scripts/eventstream_tokens.py)
  - leaf daemon with explicit source registry and the job-wrapper source
  - omega eventstream leaf / wrap CLI subcommands (lazy-loaded)
  - leaf-tunnel integration suite (podman-owned pinned broker) and the install runbook
affects: [106-02-auth-feed, 106-03-system-feeds, 106-04-ci-sink, 106-05-hardening]
actuals:
  tokens: null
  tasks: 4
  commits: 4
tech-stack:
  added: []
  patterns:
    - TLS-only hub per the shipped deploy/pulsar configs; tunnel carries TLS loopback-to-loopback
    - broker lookup redirect companion forward on the tunnel unit
    - secrets only as 0600 *_FILE paths; signing delegated to openssl so keys never enter argv or process memory
key-files:
  created:
    - deploy/eventstream/omega-eventstream-hub.service
    - deploy/eventstream/omega-eventstream-tunnel.service
    - deploy/eventstream/omega-eventstream-leaf.service
    - deploy/eventstream/hub.env.example
    - deploy/eventstream/README.md
    - omega_prime/eventstream/leaf/__init__.py
    - omega_prime/eventstream/leaf/daemon.py
    - omega_prime/eventstream/leaf/wrapper.py
    - omega_prime/scripts/eventstream_tokens.py
    - omega_prime/tests/eventstream/test_hub_deploy.py
    - omega_prime/tests/eventstream/test_leaf_daemon.py
    - omega_prime/tests/eventstream/test_leaf_wrapper.py
    - omega_prime/tests/eventstream/test_eventstream_tokens.py
    - deploy/pulsar/integration/test_leaf_tunnel_integration.py
  modified:
    - omega_prime/eventstream/topology.yaml
    - omega_prime/eventstream/cli.py
---

# Plan 106-01 Summary — tracer slice: hub, tunnel, leaf, job wrapper

## What shipped

- **Units (Task 1).** Hub unit runs the digest-pinned Pulsar image under
  podman with the repo configs layered over the image's stock configs,
  the secrets directory mounted at the configs' expected in-container
  path, and only the TLS listeners published, on loopback only. Tunnel
  unit is a box-initiated `ssh -R` with `ExitOnForwardFailure=yes` and
  SSH keepalives, destination taken from an env file (no site identifier
  in the unit). Leaf unit template carries the operator-decision-3
  account model and `Restart=on-failure`. `topology.yaml` is at stage 2.
  Artifact tests pin digest agreement, loopback-only binds, the
  names-only env example, and the absence of identifiers/secrets.
- **Token mint helper (Task 2).** `eventstream_tokens.py` mints RS256
  tokens for exactly the roles `topology.yaml` declares; the private
  key is validated like `config.py` validates credential files (regular
  file, mode 0600) and signing is delegated to `openssl`. Tokens are
  written atomically to per-role 0600 files and never printed. TTL is
  capped at the documented rotation story (DESIGN section 4.2).
- **Leaf daemon + wrapper (Task 3).** The daemon owns one SQLiteOutbox
  and one PulsarEventBus and runs the library's event-woken relay;
  sources register through one explicit registry (job-wrapper only in
  this plan; a fake second source in tests proves the seam). The
  wrapper emits queued → started → exactly one terminal event, records
  only the program name and exit code, propagates the wrapped exit
  code, and never lets an append failure change the job. Shutdown
  drains once more and reports an unclean drain in the exit code.
  `omega eventstream leaf` and `omega eventstream wrap` are lazy-loaded
  like apply/status/tail; the wrapped command's argv is never scanned
  as operator credential flags.
- **Integration suite + runbook (Task 4).** The suite owns a podman hub
  from the pinned image (repo configs layered with the CI helper's own
  merge, throwaway credentials, `--no-functions-worker` as in the CI
  owned-secure lane), drives the real daemon and wrapper across a real
  TCP forward, and asserts ordered delivery, outage buffering with
  exactly-once drain, and leaf ACL refusals. `deploy/eventstream/README.md`
  is the operator install/operate runbook for all three units.

## Verification (commands and exit codes)

- `pytest test_hub_deploy.py test_topology.py -q` — exit 0, 14 passed.
- `pytest test_eventstream_tokens.py test_config.py -q` — exit 0, 25 passed.
- `pytest test_leaf_daemon.py test_leaf_wrapper.py test_cli.py -q` — exit 0, 20 passed.
- `pytest omega_prime/tests/eventstream -q` — exit 0, **405 passed**.
- `mypy --strict omega_prime/eventstream` — exit 0, no issues (25 files).
- `ruff check` and `ruff format --check` over the eventstream trees — exit 0.
- `pytest test_docs.py test_public_repo.py -q` — exit 0, 33 passed;
  catalog/plugin/prompt_format/assemble-prompts checks — all exit 0.
- Integration command — exit 0 with **3 skipped**: the pinned image is
  not present on this box (see Live install), so the suite's skip gate
  fired as designed. The suite has not yet run against a real broker.

## Live install — partial, blocked on the broker image

Done, with receipts:

- podman installed via apt (exit 0, podman 4.9.3). Note: this box's
  system layer proved ephemeral — the binary was absent again in a
  later session; the runbook's rebuild section covers reinstall.
- Credential issuance on this box is complete (operator decision 2):
  `~/.omega-prime/pulsar/secrets/` (0700) holds the RSA-4096 JWT
  keypair (private key 0600, public key in DER form), a local TLS CA
  and hub certificate (SAN: loopback/localhost; CA key and TLS key
  0600), and nine token files, all 0600, minted by the new helper.
  Every token's signature was verified against the public key
  programmatically (exit 0; subjects and the one-year TTL checked; no
  token value was printed or logged).
- VPS readiness probe (read-only, exit 0): sshd reports
  `allowtcpforwarding yes` and `gatewayports no`, so **no sshd change
  is needed** for the tunnel; the leaf user and `/etc/omega-eventstream`
  do not exist yet; Python 3.12.3 is available.

Blocked:

- `podman pull` of the pinned image failed through the egress proxy
  (TLS handshake timeout to the registry), and the approval for the
  pull command then timed out; per instructions the pull was **not
  retried**. Without the image there is no hub to start, no topology
  apply, no tunnel to verify, and no live smoke. Remaining steps, all
  scripted in the runbook: pull the image, layer the runtime configs,
  install and start the hub unit, `omega eventstream apply`, install
  the tunnel unit, create the VPS leaf account, deliver the leaf token
  and CA over SSH (0600), install the leaf unit, run the live smoke.
  No VPS state was changed by this plan.

## Deviations (declared)

1. **TLS listeners instead of the plan text's plaintext ports.** The
   plan (after DESIGN section 3's Stage 2 sketch) describes plaintext
   loopback 6650/8080 and a tunnel forward to 6650. The shipped Phase
   105 contracts make that shape unbuildable: `deploy/pulsar/
   standalone.conf` serves TLS only (plaintext ports are 0 by design),
   `topology.yaml` pins TLS ports 6651/8443, and `config.py` refuses
   any non-IT broker URL without TLS. The realized shape keeps every
   security property the plan requires — loopback-only hub, JWT on,
   fail-closed tunnel — over TLS: hub 6651/8443, tunnel forwards the
   leaf endpoint 16650 → 6651 plus a 6651 → 6651 companion so broker
   lookup redirects land on the hub from the VPS side, leaf URL
   `pulsar+ssl://127.0.0.1:16650`. The artifact tests assert the
   realized shape.
2. **`omega-broker-internal` is mintable by the helper.** It is
   declared in `topology.yaml` as the privileged infrastructure
   identity, and the broker's own client-auth file requires its token
   at install time; the plan's role parenthetical listed the seven
   application-facing roles.
3. **Hub unit is installed as a system unit on this box** (runbook
   section 1d) rather than the user unit gray area G-3 recommends:
   this box's agent runs as root and has no user bus. The unit file is
   session-agnostic (`WantedBy=default.target`).
4. **The integration suite owns its broker via podman directly**,
   not through `eventstream_it.py`'s docker-service ownership lane
   (bound to GitHub service containers). It reuses that helper's
   config-layering merge and the owned-secure shape.
5. `cli.py` was modified exactly as this plan's file list declares
   (leaf/wrap subcommands). The plan-checker's cli.py note concerned
   plan 106-03 and does not apply here.

## Unverified

- The integration suite against a real broker (blocked as above).
- The live hub/tunnel/leaf install, topology apply against the
  persistent hub, and the live smoke (blocked as above).
- VPS leaf account, token delivery and leaf unit (not started; gated
  on the hub).
- Rule adherence by future agents.
