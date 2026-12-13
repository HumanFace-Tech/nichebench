## Decisions

1. Reconcile the existing cancellation work with the merged release before editing. Preserve complete result rows and report best-effort cleanup. Threads blocked in non-cooperative operations can still delay exit. Preserve the local drafts and stash.
2. Record evaluator provenance before changing verdicts. Hash the effective check specification, separate command observations in reports, and preserve the score formula unless a later decision explicitly changes it. Inactivity alone is not evidence of infrastructure failure. Verify one private-pack gate through authenticated behavior, not source patterns.
3. Use a public synthetic Drupal fixture with real Docker/DDEV and local scripted agent and judge responses. Assert persistence and cleanup, including preservation of an unrelated project. Start opt-in and require stability evidence before gating CI.

## Rollout

Complete and verify each phase in order. Record commit hashes and test evidence without exposing private outputs. Push only approved feature branches, never force-push, and leave merging to the maintainer.
