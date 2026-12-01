# Phase 106 — Event stream box hub + VPS leaf + tunnel + live feed sources — Context

**Gathered:** 2026-12-01 (AEDT) · **Status:** discuss complete for planning; operator decisions listed at the end are open · **Milestone:** v21 Event Stream (phases 104–108)
**Spec:** `../104-event-stream-broker-decision-and-railway-spec/DESIGN.md` (§3 Stage 2, §4, §10) · **Predecessor:** `../105-event-stream-core-library/` (complete)

<domain>
## Phase Boundary
Stand up the Stage 2 topology from DESIGN §3: a persistent Pulsar hub on this box, a publisher leaf on the VPS, a box-initiated reverse tunnel between them, and the leaf's live feed sources (DESIGN §10) publishing real events onto the hub through the Phase 105 library. No taxonomy/handler wiring (Phase 107), no timer retirement (Phase 107), no ops/chaos/no-timer gate (Phase 108), no Railway anything (Phase 108 stops at a runbook; the paid cutover is out of scope for the whole program).
</domain>

<decisions>
## Locked decisions carried from Phase 104 (cite, do not reopen)

- **D-01 Broker.** Apache Pulsar 5.0 LTS standalone, image pinned by digest (`apachepulsar/pulsar:5.0.0@sha256:7222…`, rollback `4.0.14@sha256:d404…` — both pins already recorded in `omega_prime/eventstream/topology.yaml`). Python `pulsar-client` 3.13 asyncio is the SDK. Handlers and producers depend on the broker-agnostic `EventBus` port; NATS JetStream is a documented fallback adapter, not built.
- **D-02 Not used.** No transactions (effectively-once via broker dedup + idempotent consumers), no Scalable Topics (v4 persistent topics), no geo-replication.
- **D-03 Contract.** CloudEvents 1.0 structured JSON, `ce_*` mirrored into message properties, taxonomy rooted at `omega.` (48 concrete types + open `omega.audit.*` family, shipped in `taxonomy.py`). Tenant `omega`; namespaces `sdlc, auth, job, sandbox, task, memory, control, audit, system`. Auto-topic creation off; `topology.yaml` + `omega eventstream apply` reconcile.
- **D-04 Delivery semantics.** SQLite WAL outbox; rowid = Pulsar `sequence_id`; broker dedup on. Relay is event-woken, never interval-driven. Key_Shared / Failover / Exclusive / Reader per role. Portable retry topics + explicit DLQ per subscription; DLQ raises a blocked signal. Idempotency claim ledger keyed (subscription, ce_id).
- **D-05 Timer ban (standing rule).** No timer/schedule routines anywhere in what this phase adds. Deadlines are delayed events (Phase 107 wires them); bounded I/O retry backoff in `backoff.py` is the only waiting allowed. Tunnel liveness uses SSH transport keepalives, not an application probe loop.
- **D-06 Topology (Stage 2).** Box hub: Pulsar standalone in podman, loopback only, JWT on, volume `~/.omega-prime/pulsar`. VPS leaf: own SQLite outbox, publishes over a box-initiated `ssh -R` tunnel (hub `127.0.0.1:6650` exposed to the leaf as `127.0.0.1:16650` on the VPS). Leaf sources are push streams only (journald, D-Bus, inotify, job wrappers).
- **D-07 Security.** RS256 JWT per role with namespace ACLs (roles: `omega-admin`, `omega-box`, `omega-audit`, `omega-vps-leaf`, `omega-ingress`, `omega-dashboard`, `omega-functions` — already declared in `topology.yaml`). Broker holds the public key only. TLS on non-loopback hops; the tunnel hop is loopback-to-loopback inside SSH. Admin API never public. Producer-side redaction. E2E encryption for `omega/auth` (adapter support shipped in 105-04). Secrets only via 0600 `*_FILE` paths (enforced by `config.py`).

## Locked decisions carried from Phase 105

- **D-105-01/02.** Broker image and rollback pins as above; `pulsar-client==3.13.0` is an optional extra (`eventstream`); the core suite runs broker-free on the memory adapter.
- **D-105-04.** Integration tests are marked `eventstream_integration` and run against a pinned broker via `omega_prime/scripts/eventstream_it.py` (modes `external-loopback`, `owned-secure`). The live IT file is `deploy/pulsar/integration/test_pulsar_integration.py`.
- **D-105-05/06.** Retry/DLQ live in the SDK (delayed republish + explicit DLQ topics), not broker retry-letter. Outbox relay and consumer loops are event-woken (`asyncio.Event`, awaited receive, client connected callbacks).
- **D-105-07/08.** `*_FILE`-only secrets with 0600 enforcement and redacted config reprs; `mypy --strict` on `omega_prime/eventstream`, ruff clean.

## Scope in concrete units

1. **Hub unit (this box).** A supervised service running the pinned Pulsar standalone image under podman with the repo configs (`deploy/pulsar/standalone.conf`, `bookkeeper.conf`, `functions_worker.yml`), loopback `6650`/`8080`, JWT auth on, data volume `~/.omega-prime/pulsar`. One `omega eventstream apply` run (role `omega-admin`) reconciles `topology.yaml` (stage 1 → stage 2) against it. Functions worker stays enabled in config; deploying the three shipped Functions is Phase 107 wiring, not this phase.
2. **Tunnel unit (this box).** A supervised, restart-on-exit unit holding the box-initiated reverse SSH tunnel to the VPS so the leaf sees the hub at `pulsar://127.0.0.1:16650`. `ExitOnForwardFailure=yes`; liveness from SSH keepalives. Transport amendment to DESIGN §10 is gray area G-1 below.
3. **Leaf unit (VPS).** `omega-eventstream-leaf`: a Python daemon using the Phase 105 library — its own SQLite outbox (role `omega-vps-leaf`, produce-only on `auth`, `job`, `memory`, and `sdlc/ci` per `topology.yaml`), event-woken relay to the tunnel endpoint, sources as supervised push streams. Started/stopped via the existing lazy CLI surface (`omega eventstream …`) or a module entry point; no new top-level binary name.
4. **Live feed sources (all on the leaf, per DESIGN §10).**
   - **Job wrapper** — a wrapper command that runs a command and emits `omega.job.queued/started/succeeded/failed/cancelled` around it. This is the tracer source (plan 106-01): deterministic, needs no journal or D-Bus privilege.
   - **Logins** — `journalctl -f -o json` follower filtered to sshd/sudo units → `omega.auth.session.login_started/login_succeeded/login_failed/expired/logout` (subset the journal records actually support; the mapping table is a plan deliverable, not assumed here).
   - **Tool logins** — inotify on credential-file *metadata only* (never contents) → `omega.auth.session.login_succeeded/expired`.
   - **Unit jobs/services** — systemd D-Bus `PropertiesChanged` on unit `ActiveState` → `omega.job.*`.
   - **CI on the VPS** — the job wrapper convention applied to runner/build invocations → `omega.ci.run.started/passed/failed`.
   - **Hindsight teach** — teach wrapper exit status → `omega.mem.hindsight.retained/teach_failed`.
5. **Box-side producer seam (one, already declared).** `omega_prime/ci_runners` accepts `OMEGA_CI_PUBLISHER=eventstream` but `make_publisher` raises `PublisherUnavailable` without an externally supplied sink ("use jsonl until the 00046 producer is wired"). Plan 106-04 builds that sink from the outbox + Pulsar adapter so the setting can be flipped where CI runners run. Handler/taxonomy wiring of `omega_prime/sdlc_events/` (the PR #75 core, incl. `sources/podman_events.py`) is **Phase 107**, not this phase.
6. **Consumer proof.** The tracer is proven by a consumer on the box reading the leaf's job events off the hub (Reader/`omega eventstream tail` for the live smoke; a subscription consumer in the automated test). Building product consumers is Phase 107.

## Existing code insights (verified against the tree at main, 2026-12-01)

- **Shipped and reusable:** `ports.py` (`Publisher`/`Subscriber`/`EventBus`/`Reader`/`AdminPort`, `Ack`/`Retry`/`DeadLetter` outcomes), `outbox.py` (`SQLiteOutbox`, caller-transactional, event-woken relay), `adapters/pulsar.py` (incl. auth-topic encryption), `admin.py` (dry-run/apply/status reconcile), `cli.py` (`apply`/`status`/`tail`), `config.py` (`OMEGA_EVENTSTREAM_*` env, `*_FILE` secrets, local noauth defaults `pulsar://127.0.0.1:26650` / `http://127.0.0.1:28080` for IT only), `taxonomy.py` (48 types + audit family), `topology.yaml` (roles, namespace policies, pins — but `stage: 1`, `provisioning: false`: declarative only, never applied to a persistent broker), `functions/` (three pure process-runtime Functions, tested, not deployed anywhere), `deploy/pulsar/*.conf` templates, `omega_prime/scripts/eventstream_it.py` harness.
- **Missing (this phase builds them):** any hub service definition (no podman/quadlet/systemd unit for Pulsar exists; the only `*.service` in the repo is `deploy/ci-runner-controller/omega-ci-autoscaler.service`), any leaf code, any tunnel unit, any JWT token-minting tooling, any live producer wiring. Nothing outside the library publishes to the bus today; the string `16650` appears only in planning documents.
- **Stale references to ignore:** the 105-04 summary cites integration tests at `omega_prime/tests/eventstream/integration/` — they live at `deploy/pulsar/integration/`. A comment in `.github/workflows/ci.yml` says the `eventstream-it` job is "not runnable on the pool yet" — that predates the GitHub-hosted CI retarget; executors must check the job's current status rather than trusting the comment. DESIGN §5.2's per-type schema paths and codegen were superseded by 105 R-2 (bundled schemas, handwritten models).
</decisions>

<gray_areas>
## Gray areas — recommended defaults (not operator-blocking)

- **G-3 Hub supervision form.** *Recommendation:* a systemd **user** unit on this box wrapping `podman run` with the pinned image, repo configs and the `~/.omega-prime/pulsar` volume — matches DESIGN §3 ("Pulsar standalone in podman") and keeps the hub in the operator's user session. Quadlet is the fallback if the user-unit route fights podman restarts.
- **G-4 Production ports.** *Recommendation:* hub binds loopback `6650`/`8080` exactly as DESIGN §3/§10; the IT-only `26650`/`28080` defaults in `config.py` stay IT-only. Leaf publishes to `pulsar://127.0.0.1:16650` (the tunnel endpoint), admin stays box-loopback only.
- **G-5 Functions deployment.** *Recommendation:* worker enabled (already in `functions_worker.yml`), but the three Functions are **not** deployed to the hub in this phase — they process `sdlc` topics whose producers are Phase 107 wiring. Deploying them now would run consumers with nothing to consume and blur the phase boundary.
- **G-6 Hub volume backup.** Backups are classically timed, and timers are banned. *Recommendation:* in this phase, backup is an on-demand runbook step (before upgrades/rollback drills and on operator request), recorded in `deploy/eventstream/README.md`; any automated cadence is an ops decision for Phase 108, not a cron job snuck into 106.
- **G-7 Source registration.** *Recommendation:* leaf sources are explicit modules registered in one list in the leaf daemon (no plugin discovery); plans 106-02/106-03 add modules against the registration seam plan 106-01 builds, sequenced to avoid same-file conflicts.
</gray_areas>

<hitl>
## Decisions for the operator

**Status: all four decisions APPROVED by the operator on 2026-12-01, each as recommended below.** Execution proceeds on that basis: (1) the tunnel keeps DESIGN §10's semantics carried over the Tailscale SSH connection; (2) the JWT keypair is generated on this box, the private key never leaves it, per-role tokens are minted by the 106-01 helper and the leaf token is delivered over SSH as a 0600 file; (3) the leaf runs as a dedicated system user in the `systemd-journal` group, with the D-Bus source deferring if no polkit rule is approved; (4) the ci_runners sink is built in 106-04, and flipping it live on any runner remains an operator action.

1. **Tunnel transport (amends DESIGN §10's literal text).** DESIGN §10 specifies box-initiated `ssh -R` to the VPS's public SSH endpoint with a dedicated key file. Actual access from this machine to the VPS is Tailscale SSH only (helper `~/workspace/vps-ssh/vps-ssh.sh`), and this VM has no direct egress except via proxy, so the public-SSH path cannot be the implementation. *Recommendation:* keep the DESIGN's semantics — box-initiated `ssh -R`, hub loopback-only, leaf dials nothing — carried over the Tailscale SSH connection. Operator confirmation needed because it amends a locked design's transport and the VPS sshd must permit remote forwarding for the tailnet-facing listener.
2. **JWT signing-key custody and token issuance.** No minting tooling exists; D-07 requires RS256 with the private key never on the broker. *Recommendation:* generate the keypair on this box at install time; private key stays in a 0600 `*_FILE` in the operator's secret store on the box and never leaves it; the broker gets the public key only; per-role tokens (at minimum `omega-admin`, `omega-box`, `omega-vps-leaf`) are minted by a small operator-run helper added in plan 106-01, and the leaf's token is delivered to the VPS over the existing SSH channel as a 0600 file. Operator decides the secret-store location and performs or approves the one-time issuance — secret custody is the operator's call, not the executor's.
3. **Leaf privileges on the VPS.** The journald source needs journal read access and the D-Bus source needs system-bus access; DESIGN's "DynamicUser where possible" cannot read the journal. *Recommendation:* a dedicated system user for the leaf in the `systemd-journal` group, system unit with `Restart=on-failure`; if a polkit rule for D-Bus `PropertiesChanged` is not approved, plan 106-03's D-Bus source defers and the job-wrapper/CI/teach sources still land. Operator owns the VPS account model.
4. **ci_runners sink scope.** Plan 106-04 wires the already-declared `OMEGA_CI_PUBLISHER=eventstream` seam to a real outbox sink. *Recommendation:* build the sink + tests in this phase (it is a producer source, not handler wiring), but flipping the setting on any live runner stays an operator action. Operator confirms the sink is 106 scope and not deferred to Phase 107's wiring.
</hitl>

<canonical_refs>
## Canonical References
- `.planning/phases/104-event-stream-broker-decision-and-railway-spec/DESIGN.md` — §3 topology/stages, §4 broker config, §4.2 roles, §10 VPS leaf, §13 security, §15 FMEA, §16 test strategy
- `.planning/phases/104-event-stream-broker-decision-and-railway-spec/CONTEXT.md` — D-01…D-07
- `.planning/phases/105-event-stream-core-library/105-CONTEXT.md` — D-105-01…08, R-1…R-6
- `omega_prime/eventstream/` — the library this phase deploys (ports, outbox, adapters, admin, cli, config, taxonomy, topology.yaml)
- `deploy/pulsar/` — broker config templates + `integration/test_pulsar_integration.py`
- `omega_prime/scripts/eventstream_it.py` — owned-broker test harness (prepare/start/wait/stop)
- `.github/workflows/ci.yml` — `eventstream-it` and `eventstream-ts` jobs
- `omega_prime/ci_runners/publisher.py` — the declared-but-unwired `eventstream` publisher seam (plan 106-04)
</canonical_refs>

<deferred>
## Deferred Ideas
- Deploying the three Pulsar Functions and wiring `sdlc_events` handlers/listeners onto the bus — Phase 107.
- Delayed-event deadlines, timer retirement, Command Center bridge — Phase 107.
- OTel/health/DLQ tooling polish, chaos suite, no-timer CI gate, Railway Dockerfile + cutover runbook — Phase 108 (cutover itself out of scope).
- TS SDK consumers on the VPS or box — no Node consumers named yet (104 HITL-3 default stands).
</deferred>
