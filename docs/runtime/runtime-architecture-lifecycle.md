# Runtime Tasks — Architecture & Lifecycle

> **Canonical reference:** [Runtime Task Authoring](./runtime-task-authoring.md) | [Smoke Tests](./runtime-smoke-tests.md) | [Diagnostics Playbook](./runtime-diagnostics-playbook.md) | [Reporting & Scoring](./runtime-reporting-scoring.md) | [Runtime Parallelism](./runtime-parallelism.md)

---

## What Makes Runtime Tasks Different

Every runtime task:

1. Checks out a **task branch** (`task/drupal_runtime_NNN`) from the runtime pack into an isolated workspace
2. Starts a **DDEV Drupal environment** (`ddev start` + `ddev drush cim -y`)
3. Injects `TASK.md` (from the task branch root) as authoritative agent instructions
4. Runs the **agent-under-test** (OpenCode in cage mode)
5. Captures an **artifact bundle**
6. Runs **deterministic checks** (file existence, grep, drush commands, static analysis)
7. Runs an **LLM judge** against the artifacts, retrying up to three times
8. Recomputes each manifest criterion at most once, then computes the **hybrid score**. Judge failures and runtime configuration failures are excluded from model averages, not converted to scores.

Runtime tasks are **disabled by default**. Enable with:

```yaml
evaluation:
  enable_runtime_tasks: true
```

---

## Lifecycle Stages

```
config_resolution
        │
        ▼
workspace_setup ────────────────────────────────────────┐
        │                                                │
        ▼                                                ▼
environment_bootstrap                           TASK.md injection
  (DDEV start + import)                                 │
        │                                               ▼
        ▼                                        agent_execution
                                          (OpenCode cage MUT)
        │                                               │
        ▼                                               ▼
deterministic_checks                        final workspace state
        │                                               │
        │◄───────── run.log / trajectory ───────────────┘
        ▼
  judge_scoring (optional)
        │
        ▼
    cleanup
        │
        ▼
   final score
```

Stage evidence is recorded in `runtime_trace.json` with `status: passed | failed | skipped`.

## Cancellation and cleanup

`SIGINT` and `SIGTERM` request cooperative cancellation. Queued work is skipped, and active runtime subprocesses receive a stop request while the executor attempts capture finalization, persistence of completed results, and workspace cleanup. The CLI reports the run as cancelled and exits with `130` for `SIGINT` or `143` for `SIGTERM` when it can complete that reporting path.

Cancellation and cleanup are best-effort. They have no bounded shutdown guarantee. A worker can remain blocked in an uninterruptible subprocess or other call; Python cannot forcibly stop that thread, and it can delay process exit even after the CLI's cleanup wait is interrupted. A subprocess may also finish its current operation before it observes cancellation.

During the first 10 seconds of cleanup, the CLI absorbs one extra signal to give cleanup time to finish. A further signal, or any extra signal after that window, can interrupt the main thread's wait but cannot stop a stuck worker.

The handler covers `SIGINT` and `SIGTERM`, not `SIGHUP`. Closing a terminal or losing a shell can send `SIGHUP`; `SIGKILL`, host shutdown, and power loss also bypass cleanup. In those cases, result persistence and teardown may be incomplete. Check for stale processes, containers, DDEV projects, and workspaces before another run. Follow [Environment Hygiene & Cleanup](../operations/environment-hygiene.md) to inspect and recover resources manually.

---

## Cage Mode (Default)

Runtime tasks default to `cage` mode. The cage is a Docker container that:

- Uses a DDEV-capable runtime image (default: `nichebench/opencode-ddev:2.2.5`)
- Auto-builds a derived image with ddev/docker CLI if `runtime_container_ddev_auto_build: true`
- Mounts explicit audit islands (input, output-trace, ops)
- Mounts the Docker socket (`/var/run/docker.sock`) for in-agent `ddev` commands
- Applies hardening: `--cap-drop=ALL`, `no-new-privileges`, non-root user
- Optionally uses tmpfs mounts when `runtime_container_read_only: true`

### Island Mounts

| Island | Container path | Purpose |
|---|---|---|
| input | `/nichebench/islands/input` | Read-only task inputs |
| output-trace | `/nichebench/islands/output-trace` | Artifacts + trace output |
| trace subpath | `/nichebench/islands/output-trace/trace` | Trajectory files |
| ops (optional) | `/nichebench/islands/ops` | Operational helper scripts |

`metadata.json` records `island_topology` for full auditability of which paths were mounted where.

---

## Environment Isolation

| Concern | Policy |
|---|---|
| Workspace path | `workspaces/run-<task_id>-<uuid8>/` |
| DDEV project name | `nb-<safe_task_id>-<uuid8>` — parallel-safe, never collides |
| DDEV subdomain | `https://<project-name>.ddev.site` — unique per task project |
| Host concurrency | `runtime_max_concurrent_projects` slots, default `1`, enforced across processes |
| DDEV cleanup (manual smoke) | `ddev stop --remove-data --omit-snapshot` + workspace dir deletion |
| DDEV cleanup (executor internal) | `ddev delete --omit-snapshot -y` (see `src/nichebench/execution/runtime/workspace/ddev.py`) |
| Workspace retention | Set `runtime_keep_workspaces: true` to debug |

**Never share a DDEV project between runs. Never reuse a workspace dir.**

Prerequisites on host: `docker`, `ddev`.

---

## Artifact Bundle

| Retention | Artifacts |
|---|---|
| `minimal` | `metadata.json`, `runtime_trace.json` |
| `standard` | `minimal` + `checks.json`, `final.diff`, `run.log`, `trajectory.json`, `last_phpcs.txt`, `last_phpstan.txt`, `watchdog_errors.txt` when available |
| `full` | `standard` + raw/debug/browser payloads |

Static-analysis and watchdog artifacts are intended for judge/operator inspection. The LLM judge consumes the artifact bundle; it does not execute DDEV commands directly.

---

## Deterministic Checks

Three check types:

| Type | Description |
|---|---|
| `fail_to_pass` | Command expected to fail initially, pass after MUT changes |
| `pass_to_pass` | Command that must continue to pass (e.g., existing tests) |
| `path_policy` | Restricts modifications to specific directories |

Any critical check failure → `passed=False` regardless of score.

---

## Submodule

Runtime task manifests, checks, and scripts live in:

```
src/nichebench/frameworks/drupal_runtime/data/
  → HumanFace-Tech/nichebench-drupal-runtime-pack (private submodule)
```

Task branches follow `task/drupal_runtime_NNN`. `TASK.md` at the branch root is the canonical task spec — it is injected automatically. Do not put harness internals in it.
