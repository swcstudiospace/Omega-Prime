# 106-03 Summary — System feeds: D-Bus units + wrapper CI/teach families

Status: COMPLETE AND LIVE. Branch `muse/es106-planning`, commits
`3541863` (D-Bus source), `e2ae83a` (wrapper families), `5ca06b1` and
`16c71a9` (two live-proof fixes, below). Final head verified: full
eventstream suite **462 passed** (425 at the 106-02 head + 37 new),
mypy `--strict` clean (29 files), ruff check + format clean,
docs/public-repo 33 passed, all four generator checks exit 0.

## What shipped

**D-Bus unit source** (`omega_prime/eventstream/leaf/dbus_units.py`,
source `urn:omega:eventstream:leaf-dbus-units`, daemon registry name
`dbus-units`):

- Subscribes to systemd `PropertiesChanged` for a configured unit
  list (`OMEGA_EVENTSTREAM_LEAF_DBUS_UNITS`, JSON env; absent =
  inert, the deployed default posture until configured). Never a
  poll: signals drive everything; `GetAll` snapshot reads happen
  only at (re)subscribe to reconcile what a disconnect lost, and a
  resync never invents a `started` for a run already in progress
  (terminal-only, counted).
- The transition mapping is an explicit table
  (`TRANSITION_TABLE` / `classify_transition`), asserted row by row
  in the suite: activating → started; oneshot reaching active →
  succeeded; entering failed → failed with the sanitized Result
  class as `systemd-result:<class>`; deactivating → inactive →
  cancelled (`unit-stopped`); active/activating → inactive split
  into succeeded (success Result) vs failed (error Result);
  everything else counted as observed, never guessed into an event.
- Job identity is `<unit>:<InvocationID>`; a terminal event reuses
  the id its `started` minted. Without an invocation id the source
  falls back to a per-process run counter, never to unit name alone.
- **Binding: jeepney** (pure-Python, asyncio-native), lazily
  imported, declared in the `eventstream` extra. The leaf venv
  excludes system site-packages, so the system dbus-python was not
  importable; jeepney keeps the deployment self-contained. Variants
  decode as `(signature, value)`; `InvocationID` (`ay`) is carried
  as hex. Degraded mode as designed: a permission-denied subscribe
  is classified once, the source idles until stop (no retry loop),
  and the rest of the daemon is unaffected.

**Wrapper families** (`wrapper.py` generalized; `teach.py` new;
`wrap` CLI grows `--family {job,ci,teach}`):

- CI (the DESIGN ci.run.* production point — what a wrapped CI
  invocation can honestly carry): PR context emits
  `omega.ci.run.started` (in_progress) then `passed`/`failed`,
  keyed `<repo>#<pr>`; branch context emits terminal-only
  `omega.ci.branch.passed`/`failed` keyed `<repo>@<branch>` (no
  branch started type exists in the taxonomy; none invented).
  Repo slug, head SHA and branch are derived from the checkout the
  wrapper runs in (origin URL, `rev-parse HEAD`, symbolic-ref);
  explicit options win; underivable context runs the command
  unrecorded with a stderr note — no field is ever fabricated.
- Teach: exit 0 → `omega.mem.hindsight.retained`, otherwise
  `omega.mem.hindsight.teach_failed` with a reason class only
  (`exit-code:<n>` / `signal:<n>` / `spawn-error`), keyed by bank
  (`--bank` or `OMEGA_EVENTSTREAM_LEAF_TEACH_BANK`). The
  taxonomy-required `text` field of a retained event carries the
  exit-status class `exit-code:0` — the wrapper observes a process,
  never teach content; documented in the module, not disguised.

## Operator decision 3 — NOT deferred

The D-Bus privilege is effectively in place: as the leaf user on the
VPS, `Manager.Subscribe()`, `LoadUnit` and unit property reads all
succeed under systemd's default D-Bus policy (probe run before any
code was written). No polkit rule was added and no privilege change
of any kind was made on the VPS. The degraded mode still shipped
and is unit-tested against a denying fake bus.

## Live proof (VPS leaf → hub → box tail)

Probe units (created for the proof, removed after): a oneshot
`/bin/true`, a oneshot `/bin/false`, a simple `/bin/sleep 300`;
`ssh.service` was watched but its state never touched.

- Oneshot: `started` + `succeeded`, invocation-paired.
- Failing oneshot: `started` + `failed`
  (`systemd-result:exit-code`), invocation-paired.
- Simple: `started` + `cancelled` (`unit-stopped`),
  invocation-paired.
- CI wraps in a real checkout as the deployment runs them:
  `--pr 106` → `ci.run.started`/`ci.run.passed` keyed
  `omega-probe/ci-probe#106` with the checkout's real head SHA;
  branch mode → `ci.branch.passed` keyed `omega-probe/ci-probe@main`.
- Teach wraps: `/bin/true` → `hindsight.retained`;
  `/bin/false` → `hindsight.teach_failed` (`exit-code:1`), and the
  wrap propagated exit codes 0/0/0/1 exactly.
- Box tails on `persistent://omega/job/lifecycle`,
  `persistent://omega/sdlc/ci` and
  `persistent://omega/memory/hindsight` show all of the above
  delivered; the outbox drained to 305 sent with only the newest
  auth events from the verification calls themselves pending.

Two defects were found by the live proof and fixed before close
(both are also covered by regression tests):

1. **Snapshot race** (`5ca06b1`): the first build read a property
   snapshot at signal time; systemd had often already advanced past
   the signaled state, collapsing transitions — a fast failure lost
   its `started`, and a deliberate stop was misreported as a clean
   exit. Signals carry the new property values; the source now maps
   from those values. Snapshots remain the resync mechanism only.
2. **Coalesced start** (`16c71a9`): a fast simple service's start
   arrived as a single inactive → active signal, which the table
   counted as merely observed, leaving its later `cancelled`
   unpaired. New table row `entered-active-started`: entering
   active from a not-running state is a start; a oneshot reaching
   active from inactive likewise maps to succeeded.

## Deviations

1. **`omega_prime/eventstream/cli.py` edited** (pre-declared by the
   plan-checker note): `wrap` grows `--family` and the family
   options. Declared here as required.
2. **`pyproject.toml`**: jeepney added to the `eventstream` extra —
   the binding had to be declared; the plan's file list did not
   include it.
3. **`test_leaf_daemon.py`**: registry assertion updated to include
   `dbus-units` (the same inherited seam 106-02 declared).
4. **Mapping mechanism corrected mid-flight** (snapshot-at-signal →
   signal values), per live-proof fix 1 above. The plan's
   subscription-never-poll design and mapping semantics are
   unchanged; the plan's snapshot wording was falsified by live
   evidence and the correction is recorded here and in the module
   docstring.

## Operational findings (for 106-05)

- A graceful leaf stop with the broker unreachable burns the full
  90 s `TimeoutStopSec`: the shutdown drain blocks on Pulsar client
  operations. systemd escalated and restarted the leaf cleanly both
  times it happened here, and no event was lost, but bounding the
  shutdown drain belongs on the 106-05 hardening list.
- `leaf.env` is root-owned 0600 (the daemon reads it via
  `EnvironmentFile` as root), so leaf-user shells cannot source it;
  operator wraps run as root, the established 106-01 pattern.
- The tunnel dropped repeatedly (known ts-proxy fragility) and was
  relaunched with the unit's exact command each time; the leaf
  buffered safely throughout — every probed transition is present
  in stream history, including the two misclassified cycles, which
  remain as an honest record of the pre-fix builds.
- Steady state left behind: leaf active on the final build with
  `OMEGA_EVENTSTREAM_LEAF_DBUS_UNITS=["ssh.service"]`; probe units,
  probe repo and probe venvs removed.

## Unverified

- D-Bus source across a VPS reboot (reconnect resync is
  unit-tested; no reboot occurred in this pass).
- The permission-denied degraded path against a real denying bus
  (the live bus grants the leaf access; the path is fake-tested).
- Live `ssh.service` transitions (watched, deliberately never
  driven).
- CI branch-failure and teach spawn-error paths live
  (unit-tested; live proof covered PR pass, branch pass, teach
  ok/fail).
- systemd-managed start of the hub/tunnel units on this box
  (unchanged 106-01 state).
