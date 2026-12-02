# Plan 106-02 Summary — Auth feed (journald follower + credential watcher)

Status: **complete and live.** The VPS leaf now publishes real
`omega.auth.session.*` events from the host journal over the library's
end-to-end-encrypted auth path; the box tail decrypts them with the
box-held private key. Executed in the es106 worktree on
`muse/es106-planning`, commits `d4b8bed` (journald follower), `2b8b695`
(credential watcher), `1ee19cd` (format), `7d4183b` (real PAM shapes),
`3f3c009` (logout dedupe; AF_NETLINK — superseded), `e051e89` (boot-id
unit fix, AF_NETLINK reverted).

## What shipped

### Task 1 — journald follower (`leaf/journald.py`)

`JournaldSource` follows `journalctl -f -o json` (sshd + sudo) through
an injected stream factory (default: `journalctl` subprocess with
`--after-cursor` on resume), maps records through the explicit
`MAPPING_TABLE`, and appends `PublishRequest`s to the outbox. The
journal cursor persists beside the outbox
(`leaf-journald-state.json`, atomic write, saved after each processed
record); event ids are the sha256 of the journal cursor, so resume
overlap dedupes downstream. Stream failures respawn the stream with
decorrelated-jitter backoff; append failures other than fullness count
and advance the cursor (poison-pill guard); under outbox pressure the
source pauses pulling (the journal is the buffer).

Mapping table as implemented (asserted entry by entry in
`test_leaf_journald.py`):

| Row | Evidence | Emits |
| --- | --- | --- |
| sshd-accepted | `Accepted <method> for <user> from …` | `login_succeeded` (method from record) |
| sshd-failed | `Failed <method> for [invalid user] <user> from …` | `login_failed` (reason `failed-<method>`) |
| sshd-session-opened | `pam_unix(sshd:session): session opened for user <user>(uid=N) by …` | `login_succeeded` (method `pam-session`) |
| sshd-session-closed | `pam_unix(sshd:session): session closed for user <user>` | `logout` |
| sudo-session-opened | `pam_unix(sudo:session): session opened for user <target> by <actor>(uid=N)` | `login_succeeded`, tool `sudo` (actor = invoker, `uid:<n>` fallback) |
| sudo-auth-failure | `pam_unix(sudo:auth): authentication failure; … user=<user>` | `login_failed`, tool `sudo` |

Declared non-mappings (counted, never emitted): `sshd-pam-auth-failure`
and `sshd-disconnected-user` (duplicates of `sshd-failed` /
`sshd-session-closed` — a real attempt/disconnect produces both
records, and emitting both double-reports it; verified against the
live journal), `sudo-session-closed` (record names no actor; the
payload requires one), `sudo-command` (execution is not
authentication). `login_started` and `expired` are declared
`UNMAPPED_TYPES` for journald: no honest pre-auth record exists at
sshd's default log level, and journal records evidence close, never
expiry — expiry is the credential watcher's evidence. Table +
`UNMAPPED_TYPES` cover all five auth types exactly once (test-asserted).

Patterns match the shapes this host actually emits (live recon):
PAM-opened user fields carry a `(uid=N)` suffix; sudo command lines
arrive with leading whitespace and no TTY field.

### Task 2 — credential metadata watcher (`leaf/credential_watch.py`)

`CredentialWatchSource` watches configured credential files with
inotify (libc via ctypes, stdlib only — no new dependency) on their
**parent directories**, so atomic replace is observed. It reads only
`stat` metadata of the watched paths, never contents; the real-backend
test instruments `builtins.open` / `io.open` / `os.open` /
`Path.read_bytes` / `Path.read_text` to fail if a watched path is
opened for reading, and passes with zero hits. Semantics:
write-close/replace → `login_succeeded` (method `credential-file`,
actor = file owner, session id from inode+mtime); removal → `expired`
(reason `credential-removed`, actor from the parent directory's
owner); a `<filename>.expired` sibling record appearing or being
written → `expired` (reason `expiry-record`). Payloads carry the
configured tool label, never a filesystem path. Configuration is the
`OMEGA_EVENTSTREAM_LEAF_CREDENTIAL_FILES` env var (JSON list of
`{"tool", "path"}` — deployment data; the repo carries no paths);
absent = inert source; malformed = loud `ValueError` at startup.
Directories that do not exist at start are counted
(`unwatched_targets`) and skipped, not fatal.

### Encryption provisioning (operator decision 2, completed)

No E2E keypair existed. A dedicated RSA-2048 pair was generated on
this box (`auth-e2e-private.pem` / `auth-e2e-public.pem`, 0600, in the
hub secrets directory); the private key never leaves the box. The
public key was delivered to the VPS as a 0600 leaf-owned file and is
named by both `OMEGA_EVENTSTREAM_ENCRYPTION_KEY_FILE` and
`OMEGA_EVENTSTREAM_PRIVATE_KEY_FILE` in `leaf.env`. The shipped
adapter's reader factory requires both files and re-validates both on
every protected operation; an empirical probe against the live hub
proved the produce-only leaf works with the public file in the
private slot (the native reader loads private material only when
decrypting, which the leaf never does): publish as the leaf role OK,
decrypted read-back as the box role with the real private key OK,
keyless read refused with `EncryptionUnavailable`.

## Verification (exit codes recorded in the receipt)

- Full eventstream suite at the final head: **425 passed** (405
  baseline + 13 journald + 7 credential watch), exit 0.
- `mypy --strict omega_prime/eventstream`: clean (27 files), exit 0.
- `ruff check` + `ruff format --check` over the eventstream trees:
  clean, exit 0.
- Generator checks (`catalog`, `plugin`, `prompt_format`,
  `assemble-prompts --check`): all exit 0. Docs/public-repo tests:
  33 passed.

## Live deployment and proof

- Package redeployed to the VPS the 106-01 way (tree to
  `/opt/omega-prime-src`, reinstall into `/opt/omega-prime`); the
  running leaf's registry is `{job-wrapper, journald,
  credential-watch}`. Only the leaf unit was restarted; hub and
  tunnel were not disturbed by the deployment (the tunnel had dropped
  on its own — known proxy fragility — and was relaunched with its
  unit's command; buffered events drained on its return, exactly as
  designed).
- **Gold proof:** real sshd logins on the VPS (this session's own SSH
  connections) appear on the box tail for
  `persistent://omega/auth/session`, decrypted:
  `login_succeeded` `{host: vps, tool: sshd, actor: root, method:
  publickey}` and the `pam-session` observation, `logout` on
  disconnect — exactly one logout per session after the dedupe fix.
  Outbox after drain: 19 auth events sent, 9 job events sent.
- The credential watcher is deployed **inert** on the VPS: the only
  credential stores present live under `/root`, which the leaf unit's
  `ProtectHome=yes` and the leaf account's permissions make
  unwatcheable. No watch list is configured; enabling one is an
  operator decision about the unit's sandbox posture, recorded here
  rather than improvised.

## Deviations and findings

1. **Daemon bind hook (small, declared):** the plan named registry
   registration as the only `daemon.py` change, but the Phase 105
   pressure seam (`SQLiteOutbox.pressure_event` / `is_under_pressure`)
   is only reachable through the outbox the daemon owns. `LeafDaemon.run`
   gained a ~4-line hook: sources exposing `bind_outbox(outbox)` are
   bound before start. The journald source uses it to pause under
   pressure.
2. **Leaf unit: `ProcSubset=pid` removed** (repo + installed unit).
   It hides `/proc/sys/kernel/random/boot_id`; journalctl exits
   immediately with `Failed to get boot id`, so the follower could
   never run under the 106-01 unit. `ProtectProc=invisible` is kept.
   Isolation method: a stderr-capturing spawn probe under the exact
   unit sandbox — an earlier AF_NETLINK widening (commit `3f3c009`)
   was a misdiagnosis caused by probe greps counting journal lines
   left over from an unsandboxed control run; it was reverted in
   `e051e89` once the boot-id evidence isolated the cause, and
   `RestrictAddressFamilies` is back to the 106-01 value.
3. **Observability gap (recorded, not fixed — outside plan scope):**
   the follower discards the journalctl child's stderr (`DEVNULL`),
   so a spawn-level failure presents only as silence plus a counter
   nobody reads live. Surfacing the first child error (log line or a
   stat exposed by the daemon) is a candidate for 106-05 hardening.
4. **inotify via ctypes** rather than a new dependency: the backend
   is ~100 lines over libc `inotify_init1`/`inotify_add_watch`, with
   add/remove symmetry asserted against the real backend in tests.

## Unverified

- Credential-watch behavior against a real deployment target (no
  watchable target exists on the VPS under the current unit posture;
  behavior is proven by the unit suite against the real inotify
  backend in temp dirs).
- `login_failed` and sudo rows live: no failed login or sudo
  authentication occurred during the deployment window; both are
  covered by fixtures taken from this host's real journal shapes.
- The follower across a VPS reboot (cursor resume is unit-tested;
  the leaf unit is enabled, but no reboot occurred in this pass).
