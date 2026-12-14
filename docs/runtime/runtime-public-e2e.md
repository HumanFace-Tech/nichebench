# Public runtime end-to-end test

The synthetic runtime test uses a real Docker cage and Drupal in DDEV.
Only the agent and judge responses are scripted. It does not initialize
private submodules, call a model provider, or need API keys.

Run from the repository root on a host with a working Docker daemon, DDEV,
Git, and the project's Poetry environment. Allow network access for container
images and Composer resolution. The small fixture resolves dependencies within
supported version ranges; it does not ship a Composer lock or a site snapshot.

```bash
docker info
ddev version
NICHEBENCH_RUN_DDEV_E2E=1 poetry run pytest -q tests/integration/test_public_runtime_e2e.py
```

The test checks the score and persisted artifacts from a completed run,
then sends SIGINT to a run with an active cage. It checks that interrupted
work does not produce a scored row and that the harness removes its own
workspace and containers without stopping an unrelated DDEV project.

The scripted cage has no OpenCode session database. The test does not cover
the watchdog, provider capture, review nudges, or DDEV commands from inside
the cage. Drupal setup and scoring checks run against real DDEV services.

This test is opt-in. The normal unit suite does not start Docker or DDEV.
Do not make it a required CI check until clean runners reproduce both
scenarios and teardown reliably.

## Validation status

On 2026-12-14, both scenarios passed locally in about 99 seconds with Docker
29.6.2 and DDEV 1.25.4. The interrupted run exited 130, the unrelated project
kept its containers, and no test-owned containers or DDEV projects remained.
The unit suite passed (1,672 passed, 23 skipped), as did Ruff and mypy.
Required CI coverage is deferred pending repeated runs on clean CI hosts.
