# v21 Milestone Audit - Task Dashboard

**Audited:** 2026-11-30
**Verdict:** Phases 104-106 are implemented and merged. The offline acceptance gates are closed. Four host-only evidence items remain open, so the milestone is not complete; completion and cleanup wait on the operator's decision recorded at the end of this audit.

## Phases

| Phase | Result | Evidence |
| --- | --- | --- |
| 104 Task Dashboard | complete | .planning/phases/104-task-dashboard/ |
| 105 Command Center | merged | .planning/phases/105-command-center/105-SUMMARY.md |
| 106 Command Center polish | merged | PR #58, merged 2026-10-22, merge commit db9c15e; branch head 6b14de9 is an ancestor of main |

STATE.md recorded phases 105 and 106 as local-only work. That record was stale, not wrong when written: STATE.md was last updated 2026-10-21, the day before PR #58 merged. The SOTA Hardening program reconciled STATE.md in its first phase (PR #122, merged 9bff421).

## Requirements

| Requirement | Result | Evidence |
| --- | --- | --- |
| TD-01 loopback-only bind, non-loopback host rejected | pass | Dashboard test family (below) |
| TD-02 snapshot lists panes, phases, sandbox run, jobs | pass on fixtures; live observation open | Collector and snapshot tests; live portion is gap (b) |
| TD-03 PR gate lists open PRs with CI columns | pass on fixtures; live observation open | GitHub collector tests; live portion is gap (b) |
| TD-04 tasks.json writes appear without reload | pass | Dashboard test family |
| TD-05 no secret in any response, no innerHTML with data | pass | Seeded-secret and redaction tests |
| TD-06 a dead source degrades, others keep updating | pass on fakes; live observation open | Health-strip tests; live portion is gap (b) |
| TD-07 non-GET returns 405, foreign Host rejected | pass | Dashboard test family |
| TD-08 ruff, mypy, pytest green; new dashboard tests pass | pass, one anomaly recorded below | Hosted CI and local runs (below) |

## Acceptance gates

(a) **Broad dashboard collection - closed.** The phase record left this gate open: broad collection exited 2 in the old environment on missing packages. It is closed in hosted CI: the full-suite verify job passed on all three Python versions at f94a65b (PR #122). Locally the dashboard family ran 414 passed, 1 skipped. With the dev-extra packages (hypothesis, setuptools) added to the evidence environment, the broad selector ran 417 passed, 1 failed; the one failure is recorded under Anomalies and is not counted as a pass.

(b) **Live GitHub/Herdr parity on a real 7441 instance - open.** Host-only evidence. Herdr is absent in the environment this audit was written in.

(c) **The five AC9 screenshots - open.** Host-only evidence, per .planning/phases/106-command-center-polish/106-VALIDATION.md.

(d) **Signed sandbox evidence - open.** Host-only evidence.

(e) **Real-terminal verification - open.** Host-only evidence.

Gaps (b)-(e) all need a host session with the operator's approved nonsecret fixture, as 106-VALIDATION.md specifies. None of them can be produced from this environment; they were accepted by the operator at closeout (below), not waived by this audit.

## Frontend gates

Closed locally: `npm ci` exit 0; Vitest 25 files, 126 passed, 1 skipped; production build exit 0; build-assets check exit 0. The local bundle hash differs from the committed generated asset: the check is green, the output is not byte-identical.

## Anomalies

`test_dashboard_app_fixes.py::test_package_data_build_py_collects_nested_dashboard_assets` self-skips by design when setuptools is absent, which is the locked environment, including CI. When an unpinned setuptools (84.2.1, also 80.9.0) is present, the test fails inside setuptools' own build_py machinery (Distribution script_name=None) before reaching any dashboard assertion. Recorded as an environment and test-harness incompatibility: not a dashboard defect, and not a gate pass.

Ruff and mypy on the dashboard tree are clean (exit 0). polyglot-check is not installed on this machine and was not run.

## Closeout

Closeout type: override_closeout (operator-approved 2026-12-01). The operator closed v21 Task Dashboard with gaps (b)-(e) recorded above as documented accepted gaps — the v15 precedent, which closed with GROK-03 as its one accepted gap. The four items stay on record as host-only evidence owed by a future host session; accepting them here is a scope decision, not a claim that the evidence exists.

**Milestone status: v21 Task Dashboard is complete.** Phases 104-106 are implemented and merged, the producible acceptance gates are closed with evidence, and the unproducible ones are accepted gaps.

**Cleanup:** phase directories stay under .planning/phases, matching the v17 and v19 closeouts. No archive move was run.
