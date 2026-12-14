# NicheBench

A CLI benchmarking harness for evaluating LLMs on **framework-specific tasks**. Starting with Drupal, it supports LLM-judged quiz, code-generation, and bug-fixing tasks, configuration-driven model management, and a Rich CLI.

Provided by [HumanFace Tech](https://humanfacetech.com).

## Install and quick start

```bash
# Public-only checkout. This installs the harness, not benchmark task data.
git clone --no-recurse-submodules https://github.com/HumanFace-Tech/nichebench.git
cd nichebench
poetry install

# Run tests
poetry run pytest -q tests/unit
```

Task commands require the corresponding private dataset submodule. Without access to those repositories,
the public checkout installs the harness but does not include benchmark tasks to list or run. See
[Private benchmark data](#private-benchmark-data) if you have access.

## Task Categories

| Category | Type | Notes |
|---|---|---|
| `quiz` | Classic | LLM judge selects an answer letter; parser provides an audit cross-check |
| `code_generation` | Classic | Single-turn code generation, LLM-as-a-Judge |
| `bug_fixing` | Classic | Single-shot fix plus finalization nudge |
| `drupal_runtime` | Runtime | Full agentic runtime on live DDEV |

The deprecated `code_agent` prototype has been removed. Use `drupal_runtime` for new agentic benchmark tasks. Existing result files and historical records are not removed or invalidated by this change.

**Runtime tasks are disabled by default.** Enable with `enable_runtime_tasks: true` in `nichebench.yml`.

> **Sequential default:** Runtime tasks default to one DDEV project per host. To run two concurrently, set `runtime_max_concurrent_projects: 2` and raise `parallelism` and `runtime_max_workers` to 2. See [Runtime Parallelism](docs/runtime/runtime-parallelism.md) for provider and host resource limits.

```yaml
evaluation:
  enable_runtime_tasks: true
```

## Configuration

```bash
cp nichebench.sample.yml nichebench.yml
# Edit nichebench.yml with your API keys and preferred models
```

Precedence: **CLI args > env vars > profile > defaults**

Relevant env vars:
```
GROQ_API_KEY=...
OPENAI_API_KEY=...
ANTHROPIC_API_KEY=...
NICHEBENCH_JUDGE=openai/gpt-4o
```

## Docs Shelf

| Shelf | What You'll Find |
|---|---|
| [docs/](docs/index.md) | This documentation landing page |
| [docs/architecture/](docs/architecture/index.md) | Full system architecture, ASCII diagrams, execution layers |
| [docs/runtime/](docs/runtime/index.md) | Runtime task docs: architecture, authoring, smoke tests, diagnostics, scoring |
| [docs/tasks/](docs/tasks/index.md) | Classic task docs: quiz, code generation, bug fixing |
| [docs/operations/](docs/operations/index.md) | DDEV/Docker cleanup, zombie stale-run, host hygiene |

## Private Benchmark Artifacts

Private benchmark outcomes remain private. Public documentation describes the methodology and scoring, not the outcomes of private runs. Raw results, reports, local configs, credentials, and historical internal audits are not committed; historical audits remain local-only.

## Private benchmark data

Benchmark task data is stored in private Git submodules. The public repository does not include task
files. A public-only clone can install and test the harness, but cannot list or run the benchmark tasks
without access to the relevant submodule repositories.

```bash
# After cloning, initialize submodules if your account has access
git submodule update --init --recursive

# Or clone with submodules when you have access
git clone --recurse-submodules https://github.com/HumanFace-Tech/nichebench.git
```

Submodule access is managed separately from access to this repository. The submodule URLs use SSH,
so configure SSH authentication for GitHub with an account that has access to each private repository.
If initialization fails with a permission error, ask the repository maintainer for access. Do not
publish or copy task files into this repository.

## Scoring

- **Quiz:** `LiteLLMJudge` selects a letter from the candidate answer, and NicheBench compares it with the gold letter for a binary score. The deterministic parser records `selected`, `parse_reason`, and `agrees` for audit only. An explicit abstention (`selected: null`, `pass: false`, with a non-empty explanation) is a scored zero, not an error. Judge calls retry up to 3 times; exhausted judge errors and invalid task data are counted separately as `judge_errors` and `config_errors`, and excluded from quiz averages. `--judge` selects the quiz judge model.
- **Code generation and bug fixing:** a direct `LiteLLMJudge` call scores rubric criteria. NicheBench recomputes and clamps the score from those criteria. Judge requests get up to 3 attempts after transient or parse failures; judge errors are recorded and excluded from averages.
- **Runtime:** deterministic checks and the LLM judge produce a weighted hybrid score recomputed from manifest criteria. Judge outages/malformed output and runtime setup, image, Docker, network, or CLI/configuration failures are reported as `judge_errors` or `config_errors`, not zero scores, and are excluded from model averages. Reports show `ERROR`/`N/A` for excluded rows. A critical check failure sets `passed=False`; the default threshold is `0.7`.

See [docs/runtime/runtime-reporting-scoring.md](docs/runtime/runtime-reporting-scoring.md) for full detail.

## Requirements

- Python 3.13–3.14
- Poetry for dependency management
- `docker` and `ddev` for runtime tasks
