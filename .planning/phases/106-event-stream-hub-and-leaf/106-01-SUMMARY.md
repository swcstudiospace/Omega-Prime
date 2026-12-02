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
- Integration command — exit 0 with **3 skipped** in the first pass:
  the pinned image was not present on this box, so the suite's skip
  gate fired as designed. The live-completion pass below ran it for
  real against the pinned broker.

## Live completion (second execution pass, 2026-12-02)

The pinned image reached podman storage via a curl-fetched OCI layout
assembled into the local store under the pinned name@digest (podman's
own registry pull times out at this VM's egress proxy; the digest was
verified against the topology pin with `podman images --digests`).
All remaining runbook steps were then executed live:

- **Hub (this box).** Runtime configs layered per the runbook with two
  corrections (see Deviations 7–8). The hub runs the pinned image and
  answers `omega eventstream status` with cluster `standalone` and the
  active broker; `ss` confirms 6651/8443 listen on 127.0.0.1 only. The
  hub unit is installed and enabled with install-time adaptations
  (Deviation 6); systemd on this box has no working system bus this
  boot, so the running process is the unit's ExecStart launched
  detached. Topology was applied against the live hub (Deviation 9):
  tenant, namespaces, topics, policies and grants reconciled, exit 0.
- **Tunnel.** Unit installed verbatim and enabled; the running tunnel
  is the unit's exact `ssh -N` (both forwards) over the Tailscale SSH
  connection. Verified from the VPS: 127.0.0.1:16650 and 127.0.0.1:6651
  listen, loopback only. No sshd change was needed (first-pass probe).
- **VPS leaf.** Dedicated system user `omega-eventstream-leaf`
  (nologin, `systemd-journal` group), package installed to
  `/opt/omega-prime` from the repo tree, leaf token + CA delivered
  over the SSH channel as 0600 leaf-owned files (byte-size verified,
  values never printed), `leaf.env` 0600, unit installed verbatim,
  enabled, and **active**.
- **Live smoke — passed, including a real outage cycle.** A job
  wrapped on the VPS (`omega eventstream wrap -- /bin/true`, exit 0)
  produced queued → started → succeeded in the leaf outbox; after the
  relay drained, the box-side `omega eventstream tail` showed the
  three events in order, keyed by the job id. A second wrapped job's
  events buffered in the outbox while the hub and tunnel were down
  (hub container lost in a VM system-layer rebuild) and drained
  exactly once on recovery: final tail shows 6 events, two jobs, each
  lifecycle in order under its own key, and the outbox at 6 sent /
  0 pending. The live stack was restored after the rebuild (podman
  reinstalled, units and env files recreated, hub relaunched from the
  same data/conf/secrets; stored events intact) and re-verified end
  to end (`status` OK, tunnel forwards listening, leaf active).
- **Integration suite — now runs.** `test_leaf_tunnel_integration.py`
  executes against the pinned broker (via a PATH shim that rewrites
  `podman run` to host networking + `--user 0`, the same sandbox
  adaptations as the live install; the test code itself is unchanged
  in how it drives the broker). Results in this sandbox: the delivery
  test and the leaf-ACL test **pass** consistently; the outage test
  passes standalone but failed in full-suite runs here — the captured
  logs show the suite's broker refusing connections on its own admin
  port mid-test (the JVM broker is unstable under this VM's 1.5
  shared CPUs, and the VM rebuilt its system layer mid-task, wiping
  podman entirely once). The outage semantics the test encodes were
  verified live on the real deployment (above). Suite repairs that
  were required before it could run at all are listed in Deviation 11.
- **Unit suite re-verified at the final head:** `pytest
  omega_prime/tests/eventstream -q` — exit 0, **405 passed**;
  `mypy --strict` clean; ruff check + format clean; docs/public-repo
  33 passed; catalog/plugin/prompt_format/assemble-prompts checks all
  exit 0.

### Defects found by the live pass and fixed in this pass

1. **Cross-instance relay wake (library).** The relay only woke on
   in-process appends, so a running daemon never learned about jobs
   wrapped by the separate wrapper process until a reconnect or
   restart. `SQLiteOutbox` now also pokes a sibling Unix datagram
   wake channel on commit; `serve()` listens on it. Event-driven, no
   polling; degrades to the in-process wake where AF_UNIX is absent.
2. **Failure back-off could sleep forever (library).** After a failed
   pass whose publish never settled (e.g. producer creation failed),
   no wake could ever arrive. The post-failure wait is now bounded by
   the same back-off delay; the success path stays purely event-woken.
   The existing anti-hot-loop unit test still passes.
3. **Daemon shutdown could stall (leaf).** The final drain queued
   behind serve()'s in-flight pass on the relay lock. Shutdown now
   cancels the relay task before the final pass; an interrupted send
   leaves its row pending for that pass to retry.

### Operational findings (for 106-05's runbook)

- **Broker deduplication vs outbox loss.** Deduplication is enabled
  and keyed by (producer name, sequence id). A leaf whose outbox file
  is lost and recreated restarts sequence ids at zero, and the broker
  then silently drops its events as duplicates until the ids pass the
  old high-water mark (reproduced against a test broker). The outbox
  file is therefore part of the leaf's identity: back it up, and
  never pair a fresh outbox with an existing producer name.
- **The Tailscale SSH proxy on this box is fragile for long-lived
  sessions**: tunnel ssh processes died repeatedly when their
  ProxyCommand (`ts-proxy.py`) crashed at shutdown. The tunnel unit
  itself is correct; on this box the tunnel may need re-launching
  after proxy crashes, and the leaf's outbox buffers safely meanwhile.
- `omega eventstream tail` buffers its stdout when piped (the CLI's
  `_emit` never flushes): use `PYTHONUNBUFFERED=1` when piping it, or
  the events are lost if the tail is killed before the buffer fills.

### Addendum — fixed build live on the leaf

The branch's fixed package was redeployed to the VPS leaf
(`/opt/omega-prime`, from head `2ce93c7`) and the leaf restarted onto
it. A third wrapped job then proved the fixes in production: its
events appended while the tunnel was down (another proxy crash),
sat pending in the outbox, and drained automatically once the
tunnel was relaunched — no daemon restart, no manual relay. Final
state: outbox 9 sent / 0 pending; the box tail shows 9 events,
three jobs, each lifecycle in order under its own key.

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
6. **Installed hub unit differs from the repo unit (sandbox-forced).**
   This VM cannot create network namespaces, so the installed unit
   replaces the repo unit's `--publish` flags with `--network host`
   (the layered conf binds the broker to 127.0.0.1, so the listeners
   remain loopback-only, verified with `ss`), and adds `--user 0`:
   the image's uid 10000 cannot read the root-owned 0600 secrets.
   Podman storage was likewise adapted (vfs driver, home-directory
   graphroot, cgroupfs manager) via `/etc/containers` config. The
   repo unit is unchanged; 106-05 should fold these adaptations into
   the runbook for sandbox-class hosts.
7. **functions_worker.yml is merged, not copied.** Runbook step 1c's
   wholesale copy of the repo's sparse override over the stock file
   drops keys the Functions worker requires (it NPEs at startup).
   The live layering merges repo-over-stock with the CI helper's
   `_merge_properties`, as the integration suite does. The runbook
   text still shows the wholesale copy — a runbook bug for 106-05.
8. **Install-time config layer.** The live `standalone.conf` adds
   `bindAddress=127.0.0.1` alongside the repo's `advertisedAddress`
   so host networking cannot expose the broker off-loopback.
   Secrets/data directory modes were relaxed to 0750/0770 (files
   remain 0600) because container bind access checks run as group
   root in this sandbox.
9. **Topology applied through the library, not the CLI.** The
   shipped `omega eventstream apply` always reconciles Functions and
   raises by design against an authenticated broker (no verified
   least-privilege FunctionAuthProvider exists yet), so it can never
   complete here. The live apply called
   `PulsarAdminPort.reconcile(dry_run=False, functions=False)`
   directly — the same code path with Functions deferred to Phase
   107 per G-5. Box-side CLI commands also need the proxy environment
   sanitized on this box (httpx 0.29 rejects its `NO_PROXY` value).
10. **Processes launched detached, units enabled.** This box's
    systemd has no working system bus this boot, so hub and tunnel
    run as detached launches of their units' exact commands while
    the units sit installed and enabled. The VPS leaf runs under
    real systemd control.
11. **Integration suite repairs (test file only).** Four latent bugs
    kept the suite from ever running against a real broker, all
    fixed without touching an assertion: `_REPO_ROOT` was one level
    short (`parents[2]` → `parents[3]`); the stock-conf copy-through
    read directories as files; `_make_credentials` never wrote the
    `broker-internal.token` filename `standalone.conf` points the
    broker's own client auth at (without it the standalone bootstrap
    cannot authenticate and never creates the cluster, so tenant
    creation 412s); the readiness wait now requires the `standalone`
    cluster to be present, not just HTTP 200. Two choreography
    repairs followed from running it: per-test producer identities
    (broker deduplication, see Operational findings) and the outage
    test synchronizing on the drain itself, with its subscription at
    Latest so the delivery test's retained events cannot replay into
    its assertions on the shared session topic.

## Unverified

- The integration suite's outage test in a full-suite run on this
  sandbox (broker instability under this VM's CPU share; it passes
  standalone, and the outage semantics are verified live — see Live
  completion). On an unloaded CI host the suite is expected to run
  all three tests green; that run has not happened yet.
- systemd-managed start of the hub and tunnel units on this box
  (no working system bus this boot; units are installed and enabled,
  and their exact commands are verified running detached).
- Rule adherence by future agents.
