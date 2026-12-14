## 1. Cooperative cancellation

- [x] 1.1 Audit the dirty diff against merged `main`; identify stale, complete and unfinished changes. Exclude the two task drafts, stash and prototype.
- [x] 1.2 Reconcile onto merged `main`; fix findings and document completed results, best-effort cleanup and stuck-worker limits.
- [x] 1.3 Run full tests, Ruff, mypy and live SIGINT/SIGTERM checks. Verify task-owned cleanup and unrelated-project preservation.
- [x] 1.4 Review, scan for secrets, email and home paths, and commit selectively using Conventional Commits.
- [x] 1.5 Push with upstream and open [PR #4](https://github.com/HumanFace-Tech/nichebench/pull/4). Maintainer merged it as `696d180`; [CI](https://github.com/HumanFace-Tech/nichebench/actions/runs/49180098659) passed on Python 3.13 and 3.14.

## 2. Trustworthy evaluation

- [x] 2.1 Record evaluator revision and effective check hash with every result.
- [ ] 2.2 Report command observations separately without changing their numeric contribution yet.
- [ ] 2.3 Require positive evidence before excluding a watchdog stall as infrastructure.
- [ ] 2.4 Replace one brittle private-pack gate with an authenticated behavior check that verifies an actionable denial and an authorized success. Verify known-good, baseline and always-deny cases privately.
- [ ] 2.5 Verify and record commits and evidence.

## 3. Reproducible runtime lifecycle test

- [ ] 3.1 Add a tiny public synthetic fixture and scripted agent and judge responses.
- [ ] 3.2 Verify real Docker/DDEV setup, scoring, persisted output, teardown, interruption and preservation of an unrelated project.
- [ ] 3.3 Document opt-in execution. Require CI only after stability is demonstrated.
- [ ] 3.4 Record commits and test results, then write a short status note.
