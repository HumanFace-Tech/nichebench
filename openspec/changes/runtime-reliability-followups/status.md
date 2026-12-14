# Status

Phase 1 shipped in `a45edce`. The maintainer merged
[PR #4](https://github.com/HumanFace-Tech/nichebench/pull/4) as `696d180` on
2026-12-13 at 23:44 UTC. [CI](https://github.com/HumanFace-Tech/nichebench/actions/runs/49180098659)
passed on Python 3.13 and 3.14.

- The cancellation-only candidate returned 130 for SIGINT and 143 for SIGTERM.
  No benchmark containers, DDEV projects or workspaces remained. The unrelated
  project's containers retained their IDs and states.
- The candidate diff scan found no matches for credential patterns, email
  addresses or local home paths.
- Independent review confirmed the branch excludes the old private-results
  history and the cancellation candidate preserves the existing Drush scoring
  predicates.
- The cancellation-only candidate passed 1,645 unit tests (19 skipped), Ruff,
  and mypy. After hook formatting and a test annotation fix, 93 targeted
  tests, Ruff, mypy, and the commit hooks passed.
- Follow-ups start from clean `main` at `696d180`. The old checkout, drafts,
  stash, and supervisor prototype are unchanged. Only the public-checkout
  docs (`c98324f`) were replayed; the separate Drush scoring changes are not
  part of cancellation.

## Evaluator validity

- 2.1: Added evaluator revision and effective check hash without changing
  scoring. Verified JSONL persistence for all four categories. Full unit
  suite: 1,652 passed, 23 skipped. After review adjustments: 77 focused tests
  passed, 1 skipped; Ruff and mypy passed.
- 2.2: Runtime details report observed and unobserved commands per trial
  without printing command text in that section or changing scores. Rendering
  tests: 167 passed. Full unit suite: 1,655 passed, 23 skipped; Ruff and mypy passed.
- 2.3: Evaluator revision 2 keeps watchdog stalls in model averages unless an
  infrastructure failure is independently established. Tests cover mixed
  log messages, both watchdog markers, the setup-failure contrast, and a
  scored-zero result. Full unit suite: 1,669 passed, 23 skipped before the
  review adjustment. Afterward: 317 focused tests, Ruff, and mypy passed.
