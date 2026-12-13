# NicheBench Documentation

NicheBench is a CLI benchmarking harness for evaluating LLMs on **framework-specific tasks**. Starting with Drupal, it supports judge-based quiz and code/bug evaluation, configuration-driven model management, and a Rich CLI.

## Docs Shelves

### [Architecture](./architecture/index.md)
Full system design — execution layers, repo shelves, scoring internals, ASCII diagrams.

### [Runtime Tasks](./runtime/index.md)
Agentic Drupal runtime tasks on live DDEV. Covers architecture/lifecycle, task authoring, smoke tests, diagnostics playbook, and reporting/scoring semantics.

### [Classic Tasks](./tasks/index.md)
Non-runtime task categories: quiz, code generation, bug fixing.

### [Operations](./operations/index.md)
DDEV/Docker cleanup, zombie stale-run procedures, local config/run hygiene, and maintenance scripts.

## Benchmark Artifact Privacy

Public documentation describes the benchmarking methodology and scoring, not private run outcomes. Raw results, reports, local configs, credentials, and historical internal audits are not committed; historical audits remain local-only.

## Quick Reference

```bash
# Install
poetry install

# List available tasks
poetry run nichebench list

# Run a task
poetry run nichebench run drupal quiz
poetry run nichebench run drupal_runtime runtime --ids drupal_runtime_001

# Tests
poetry run pytest -q tests/unit
```

## Task Categories

| Category | Type | Notes |
|---|---|---|
| `quiz` | Classic | LLM judge selects the answer letter; parser provides an audit cross-check |
| `code_generation` | Classic | Single-turn code generation, LLM-as-a-Judge |
| `bug_fixing` | Classic | Single-shot fix with a finalization nudge, LLM-as-a-Judge |
| `drupal_runtime` | Runtime | Full agentic runtime on live DDEV. **Enable with** `evaluation.enable_runtime_tasks: true` |

## Quality Gates (Contributors)

Code changes require the unit gates to pass before committing:

```bash
poetry run pytest -q tests/unit
poetry run ruff check src tests
poetry run mypy src
```

Runtime smoke additionally requires Docker + DDEV. See [AGENTS.md](../AGENTS.md#quality-gates) for the full procedure and sequential-DDEV constraint.

## Configuration

Copy `nichebench.sample.yml` → `nichebench.yml`. See [Architecture](./architecture/index.md) for full config reference.

Precedence: **CLI args > env vars > profile > defaults**

## Submodules

| Submodule | Repo | Purpose |
|---|---|---|
| `src/nichebench/frameworks/drupal/data` | `nichebench-data-drupal` | Quiz / code_gen / bug_fixing tasks |
| `src/nichebench/frameworks/drupal_runtime/data` | `nichebench-drupal-runtime-pack` | Runtime task manifests, checks, scripts |

Both benchmark data submodules are private. Listing or running tasks requires authorized
access to the relevant submodule repository; a public-only checkout includes the harness but
not the task data. With access, clone with `git clone --recursive` or run
`git submodule update --init --recursive`.
