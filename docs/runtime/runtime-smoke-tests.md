# Runtime Smoke Tests

> **Related:** [Architecture & Lifecycle](./runtime-architecture-lifecycle.md) | [Task Authoring](./runtime-task-authoring.md) | [Diagnostics Playbook](./runtime-diagnostics-playbook.md) | [Runtime Parallelism](./runtime-parallelism.md)

---

Smoke tests validate a Drupal runtime environment (DDEV, Drush, database, and config) using read-only probes. Run them against an isolated, already-bootstrapped workspace before a benchmark batch.

## Public-only checkouts

The harness repository's runtime task data is in a private Git submodule. A public-only checkout does
not include that task data, so it cannot provide a task baseline for this procedure. The smoke script
itself is part of the harness and can be run against a separately prepared Drupal DDEV workspace. To
run benchmark tasks, you need access to and must initialize the relevant private submodule; see the
[README](../../README.md#private-benchmark-data).

## Smoke Procedure

Smoke tests are **environment preflight only** — they validate the DDEV/Drush/Drupal stack is healthy. They do **not** run the runtime executor, inject tasks, or evaluate judge scoring.

The procedure runs five read-only probes against an **existing, already-bootstrapped** DDEV workspace — typically one created by the runtime harness during a prior task execution, or a task baseline that has already been brought up by its owning task pack.

> **Bootstrap is owned by the workspace or task pack, not the public harness.** This procedure does not bootstrap a fresh baseline. If you have access to a task pack, use its own documentation to prepare a workspace. This smoke test does not assert that any task-pack bootstrap script works on a fresh checkout.

```bash
# Run from the harness repository root against an existing, bootstrapped workspace
python scripts/runtime_smoke.py \
  --workspace /path/to/workspace \
  --json

# 2. Inspect output
# Expected: all 5 checks pass

# 3. Cleanup
ddev stop --remove-data --omit-snapshot
```

> **Source-tree safety:** Always run smoke against an **isolated workspace**, never the nichebench source tree. DDEV projects must not be started inside the harness source directory.

## What the Smoke Script Validates

`runtime_smoke.py` probes the DDEV environment with **five read-only checks**:

| # | Check | Command | Timeout |
|---|---|---|---|
| 1 | `ddev_status` | `ddev status` | 60s |
| 2 | `composer_validate` | `ddev composer validate --no-interaction` | 120s |
| 3 | `drush_status` | `ddev drush status --fields=bootstrap,drupal-version` | 60s |
| 4 | `drush_sql_query` | `ddev drush sql:query SELECT 1` | 30s |
| 5 | `drush_config_status` | `ddev drush config:status` | 60s |

All checks are **read-only probes** — no repair, no task injection, no artifact emission.

> **Note — `drush_config_status` is stricter than exit-code-only.**
> Drush's `config:status` command can exit 0 even when drift exists between the
> active config and `config/sync/`. The smoke check therefore requires **both**:
> (a) the command exits 0, **and** (b) stdout contains the `No differences`
> sentinel that Drush emits when the active config matches the sync directory.
> If drift is detected, the check fails with a `failure_reason` that points at
> `ddev drush config:import` / `config:export` as remediation.

## Smoke Exit Codes

| Code | Meaning |
|---|---|
| `0` | All checks passed — environment is healthy |
| `1` | One or more checks failed — investigate Drush output |
| `2` | Setup failed — workspace not found or not a DDEV project |

## JSON Output Schema

When `--json` is passed, `runtime_smoke.py` outputs:

```json
{
  "workspace": "/path/to/workspace",
  "total": 5,
  "passed": 5,
  "failed": 0,
  "checks": [
    {
      "name": "ddev_status",
      "command": "ddev status",
      "passed": true,
      "returncode": 0,
      "stdout": "...",
      "stderr": "",
      "failure_reason": ""
    },
    ...
  ]
}
```

`failure_reason` is an empty string for passing checks. For failing checks it
explains why — non-zero exit, missing success marker, command timeout, or
launch failure.

## DDEV concurrency

The default host limit is one runtime project at a time. A smoke test uses an
existing workspace, so do not run multiple smoke procedures against the same
project. Separate projects can run concurrently when configured; see
[Runtime Parallelism](./runtime-parallelism.md) for host slots, resource limits,
and verification steps.

## When to Run Smoke Tests

| Event | Required? |
|---|---|
| After DDEV version upgrade | Yes |
| After Drupal core/module upgrade | Yes |
| Before a full benchmark batch | Yes |
| Against a newly bootstrapped workspace | Yes |

## Common Failures

### DDEV won't start

```bash
ddev describe  # check for port conflict
ddev poweroff && ddev start
```

### `composer_validate` fails

```bash
ddev composer validate   # retry manually
```

### Drush bootstrap fails

```bash
ddev drush status         # check bootstrap and Drupal version
ddev drush cim -y         # retry config import
```

### SQL query fails

```bash
ddev drush sql:connect     # verify database is reachable
```

### Config status non-zero

```bash
ddev drush config:status   # list sync issues manually
```
