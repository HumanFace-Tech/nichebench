## 1. Cooperative cancellation

- [x] 1.1 Audit the dirty diff against merged `main`; identify stale, complete and unfinished changes. Exclude the two task drafts, stash and prototype.
- [x] 1.2 Reconcile onto merged `main`; fix findings and document completed results, best-effort cleanup and stuck-worker limits.
- [x] 1.3 Run full tests, Ruff, mypy and live SIGINT/SIGTERM checks. Verify task-owned cleanup and unrelated-project preservation.
- [x] 1.4 Review, scan for secrets, email and home paths, and commit selectively using Conventional Commits.
- [x] 1.5 Push with upstream and open [PR #4](https://github.com/HumanFace-Tech/nichebench/pull/4). Maintainer merged it as `696d180`; [CI](https://github.com/HumanFace-Tech/nichebench/actions/runs/49180098659) passed on Python 3.13 and 3.14.

## 2. Trustworthy evaluation

- [x] 2.1 Record evaluator revision and effective check hash with every result.
- [x] 2.2 Report command observations separately without changing their numeric contribution yet.
- [x] 2.3 Require positive evidence before excluding a watchdog stall as infrastructure.
- [ ] 2.4 Replace one brittle private-pack gate with an authenticated behavior check that verifies an actionable denial and an authorized success. Verify known-good, baseline and always-deny cases privately.
- [ ] 2.5 Verify and record commits and evidence.

## 3. Reproducible runtime lifecycle test

- [x] 3.1 Add a public synthetic fixture and scripted agent and judge responses (`117c8d6`).
- [x] 3.2 Verify real Docker/DDEV setup, scoring, persistence, SIGINT exit 130, and teardown without disturbing an unrelated project (`5e2fdf6`, `8e82b71`). Both live tests passed.
- [x] 3.3 Document opt-in execution (`394d2e0`). CI remains unchanged until the test is stable on clean runners.
- [x] 3.4 Record commits and test results in [the status note](status.md).
