"""Opt-in end-to-end test of the public runtime lifecycle.

The test drives the **production** runtime path — real ``TestExecutor``,
real ``Workspace`` (git clone + DDEV start), real cage container, real
deterministic checks, real judge parsing, real persistence and real
teardown — against the synthetic public fixture in
``tests/fixtures/runtime_e2e/``.  Nothing about the runtime is reimplemented
here: the subprocess controller (:mod:`tests.integration.runtime_e2e_controller`)
uses the same executor, dispatcher, cancellation handling, persistence
helpers and scorer as a normal ``nichebench run`` invocation.

Running the task in a subprocess is what makes a *real* ``SIGINT`` possible:
the parent test interrupts the controller while the cage container is still
running, and the production cancellation and teardown paths have to cope.

Opt-in
------
The test is skipped unless ``NICHEBENCH_RUN_DDEV_E2E=1`` is set.  The default
run has **no side effects**: no image is built, no DDEV project is created and
no container is started.  When the variable *is* set, a missing tool is a
hard failure with a clear message, not a silent skip.

Coverage
--------
* ``runtime_e2e_change`` — the scripted agent appends one marker line: the
  run is scored, the row is persisted, and the DDEV project and the
  workspace are torn down.
* ``runtime_e2e_block`` — the scripted agent blocks: the run is interrupted
  with ``SIGINT``, the process exits ``130``, and **no** row is persisted for
  the active task.

Both runs keep a real, unrelated sentinel DDEV project alive and unchanged
(same container ids, running and healthy) — the runtime lifecycle must not
disturb projects it does not own.

Ownership
---------
Every resource is identified by *this run's* location: the DDEV projects by
their ``approot`` inside the run's workspace root, the containers by their
actual bind mount / ``com.ddev.approot`` label.  Nothing is selected by a
name prefix, so a concurrent run on the same host is never touched.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "runtime_e2e"
CONTROLLER = Path(__file__).resolve().parent / "runtime_e2e_controller.py"
JUDGE_RESPONSE = FIXTURE_DIR / "judge" / "runtime_e2e_change_response.json"

OPT_IN_ENV = "NICHEBENCH_RUN_DDEV_E2E"
REQUIRED_TOOLS = ("docker", "ddev", "git")

#: Wall-clock budget for one controller run (composer install + Drupal install).
CONTROLLER_TIMEOUT_SECONDS = 2400

pytestmark = pytest.mark.skipif(
    os.environ.get(OPT_IN_ENV) != "1",
    reason=f"set {OPT_IN_ENV}=1 to run the DDEV/Docker runtime E2E test",
)


# --------------------------------------------------------------------------
# host helpers
# --------------------------------------------------------------------------


def _run(cmd: List[str], cwd: Optional[Path] = None, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    """Run a command and return the completed process (never raises)."""
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _ddev_projects() -> List[Dict[str, str]]:
    """Return the DDEV projects registered on this host.

    ``ddev list -j`` prints a JSON object whose ``raw`` array holds one row
    per project (``name``, ``approot``, ...).  A missing or malformed list is
    an error: it must never be read as "no projects".
    """
    result = _run(["ddev", "list", "-j"])
    if result.returncode != 0:
        raise AssertionError(f"ddev list -j failed:\n{result.stdout}\n{result.stderr}")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"ddev list -j did not return JSON: {exc}\n{result.stdout[:400]}") from exc
    rows = payload.get("raw") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise AssertionError(f"ddev list -j returned no 'raw' project rows: {result.stdout[:400]}")
    projects: List[Dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict) or "name" not in row or "approot" not in row:
            raise AssertionError(f"ddev list -j returned a malformed project row: {row!r}")
        projects.append({"name": str(row["name"]), "approot": str(row["approot"])})
    return projects


def _projects_under(root: Path) -> List[str]:
    """Names of the DDEV projects whose approot lives inside *root*."""
    resolved = root.resolve()
    names: List[str] = []
    for project in _ddev_projects():
        approot = Path(project["approot"]).resolve()
        if approot != resolved and approot.is_relative_to(resolved):
            names.append(project["name"])
    return names


def _docker_ids(*filters: str) -> List[str]:
    """Return the ids of the containers matching the given docker filters."""
    cmd = ["docker", "ps", "--all", "--format", "{{.ID}}"]
    for docker_filter in filters:
        cmd += ["--filter", docker_filter]
    result = _run(cmd)
    if result.returncode != 0:
        raise AssertionError(f"docker ps failed:\n{result.stdout}\n{result.stderr}")
    return result.stdout.split()


def _container_labels(container_id: str) -> Dict[str, str]:
    """Return the labels of a container (empty when it has none)."""
    result = _run(["docker", "inspect", "--format", "{{json .Config.Labels}}", container_id])
    try:
        labels = json.loads(result.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return {}
    return labels if isinstance(labels, dict) else {}


def _container_mount_sources(container_id: str) -> List[Path]:
    """Return the host paths a container binds into itself."""
    result = _run(["docker", "inspect", "--format", "{{range .Mounts}}{{.Source}}\n{{end}}", container_id])
    return [Path(line) for line in result.stdout.splitlines() if line.strip()]


def _container_state(container_id: str) -> Tuple[str, str]:
    """Return the ``(status, health)`` of a container."""
    result = _run(
        [
            "docker",
            "inspect",
            "--format",
            "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
            container_id,
        ]
    )
    parts = result.stdout.strip().split()
    return (parts[0] if parts else "", parts[1] if len(parts) > 1 else "")


def _ddev_containers(root: Path, *, exact: bool = False) -> List[str]:
    """Ids of the DDEV containers whose approot lives inside *root*.

    With ``exact`` the approot must be *root* itself; otherwise any approot
    below *root* matches.
    """
    target = root.resolve()
    ids: List[str] = []
    for container_id in _docker_ids("label=com.ddev.approot"):
        approot = _container_labels(container_id).get("com.ddev.approot", "")
        if not approot:
            continue
        resolved = Path(approot).resolve()
        if resolved == target or (not exact and resolved.is_relative_to(target)):
            ids.append(container_id)
    return sorted(ids)


def _run_containers(workspace_root: Path) -> List[str]:
    """Ids of the containers this run owns.

    The cage container is found through its ``nichebench.role=opencode-cage``
    label plus an actual bind mount into the run's workspace; the DDEV
    project containers through their ``com.ddev.approot`` label.  Both are
    scoped to this run's workspace root, so a concurrent run is never
    selected.
    """
    root = workspace_root.resolve()
    ids: List[str] = []
    for container_id in _docker_ids("label=nichebench.role=opencode-cage"):
        sources = _container_mount_sources(container_id)
        if any(source.resolve().is_relative_to(root) for source in sources):
            ids.append(container_id)
    ids.extend(_ddev_containers(root))
    return sorted(ids)


def _wait_for_healthy_containers(approot: Path, timeout: float = 300.0) -> List[str]:
    """Wait until the project's containers run and are healthy; return their ids."""
    deadline = time.monotonic() + timeout
    while True:
        ids = _ddev_containers(approot, exact=True)
        states = {container_id: _container_state(container_id) for container_id in ids}
        healthy = bool(ids) and all(
            status == "running" and health in ("healthy", "none") for status, health in states.values()
        )
        if healthy:
            return ids
        if time.monotonic() > deadline:
            raise AssertionError(f"the containers of {approot} did not become healthy: {states}")
        time.sleep(1.0)


def _read_details(workdir: Path) -> List[Dict[str, Any]]:
    """Read every persisted details row of the run (empty when there is none)."""
    rows: List[Dict[str, Any]] = []
    for details in sorted(workdir.glob("results/**/details.jsonl")):
        for line in details.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _artifact_dir(workdir: Path, task_id: str) -> Path:
    """Return the directory the runtime artifact bundle was written to."""
    matches = sorted(workdir.glob(f"results/**/runtime/{task_id}"))
    assert matches, f"no runtime artifact directory for {task_id} under {workdir}"
    return matches[0]


def _prepare_source_repo(task_id: str, target: Path) -> Path:
    """Build the throwaway git source repo for one fixture task."""
    script = FIXTURE_DIR / "prepare_source_repo.sh"
    result = _run(["bash", str(script), task_id, str(target)], timeout=300)
    assert result.returncode == 0, f"prepare_source_repo.sh failed:\n{result.stdout}\n{result.stderr}"
    return target


def _run_controller(
    workdir: Path,
    manifest: Path,
    image: str,
    judge_response: Optional[Path] = None,
    interrupt: bool = False,
    parallelism: int = 1,
) -> subprocess.CompletedProcess[str]:
    """Run the controller subprocess in its own session (own process group)."""
    env = dict(os.environ)
    # Exercise the sources next to this test, not whatever is installed.
    src = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    cmd = [
        sys.executable,
        str(CONTROLLER),
        "--manifest",
        str(manifest),
        "--workdir",
        str(workdir),
        "--image",
        image,
        "--parallelism",
        str(parallelism),
    ]
    if judge_response is not None:
        cmd += ["--judge-response", str(judge_response)]
    if interrupt:
        cmd.append("--interrupt")
    try:
        return subprocess.run(
            cmd,
            cwd=str(workdir),
            env=env,
            capture_output=True,
            text=True,
            timeout=CONTROLLER_TIMEOUT_SECONDS,
            check=False,
            start_new_session=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(f"the controller did not finish within {CONTROLLER_TIMEOUT_SECONDS}s") from exc


def _cleanup_run_resources(workdir: Path) -> None:
    """Remove what this run left behind.

    Fallback only: every test asserts the production cleanup first.  The
    resources are selected by this run's location, never by a name prefix.
    """
    workspace_root = workdir / "workspaces"
    try:
        for name in _projects_under(workspace_root):
            _run(["ddev", "delete", "--omit-snapshot", "-y", name], timeout=900)
    except AssertionError:
        pass
    try:
        for container_id in _run_containers(workspace_root):
            _run(["docker", "rm", "-f", container_id], timeout=300)
    except AssertionError:
        pass
    shutil.rmtree(workspace_root, ignore_errors=True)


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def e2e_prerequisites() -> None:
    """Fail loudly when the test was opted in but the host cannot run it."""
    missing = [tool for tool in REQUIRED_TOOLS if shutil.which(tool) is None]
    if missing:
        pytest.fail(f"{OPT_IN_ENV}=1 is set but these tools are missing on this host: {', '.join(missing)}")
    if not FIXTURE_DIR.is_dir():
        pytest.fail(f"runtime E2E fixture is missing: {FIXTURE_DIR}")
    if not CONTROLLER.is_file():
        pytest.fail(f"runtime E2E controller is missing: {CONTROLLER}")


@pytest.fixture(scope="module")
def cage_image(e2e_prerequisites: None) -> Iterator[str]:
    """Build the fixture cage image under a unique, owned tag."""
    tag = f"nichebench/runtime-e2e-shim:e2e-{uuid.uuid4().hex[:8]}"
    build = _run(["docker", "build", "-t", tag, str(FIXTURE_DIR / "agent")], timeout=900)
    assert build.returncode == 0, f"docker build failed:\n{build.stdout}\n{build.stderr}"
    try:
        yield tag
    finally:
        _run(["docker", "image", "rm", "-f", tag], timeout=300)


@dataclass
class Sentinel:
    """A disposable DDEV project that the runtime lifecycle must not touch."""

    name: str
    project_dir: Path
    container_ids: List[str]


@pytest.fixture(scope="module")
def sentinel(e2e_prerequisites: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Sentinel]:
    """Create a disposable, unrelated DDEV project that must survive the runs."""
    root = tmp_path_factory.mktemp("sentinel")
    project_dir = root / "project"
    (project_dir / ".ddev").mkdir(parents=True)
    (project_dir / "web").mkdir()
    (project_dir / "web" / "index.php").write_text("<?php\n", encoding="utf-8")
    # The name deliberately does not use the harness' "nb-" prefix, so it can
    # never be confused with a project the runtime lifecycle owns.
    name = f"e2e-sentinel-{uuid.uuid4().hex[:8]}"
    (project_dir / ".ddev" / "config.yaml").write_text(
        "\n".join(
            [
                f"name: {name}",
                "type: drupal",
                "docroot: web",
                'php_version: "8.3"',
                "webserver_type: nginx-fpm",
                "database:",
                "  type: mariadb",
                '  version: "10.11"',
                "corepack_enable: false",
                'composer_version: "2"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    try:
        start = _run(["ddev", "start"], cwd=project_dir, timeout=900)
        assert start.returncode == 0, f"sentinel ddev start failed:\n{start.stdout}\n{start.stderr}"
        container_ids = _wait_for_healthy_containers(project_dir)
        yield Sentinel(name=name, project_dir=project_dir, container_ids=container_ids)
    finally:
        _run(["ddev", "delete", "--omit-snapshot", "-y"], cwd=project_dir, timeout=900)


def _assert_sentinel_untouched(sentinel: Sentinel) -> None:
    """Assert the sentinel project and its containers are unchanged."""
    container_ids = _ddev_containers(sentinel.project_dir, exact=True)
    assert (
        container_ids == sentinel.container_ids
    ), f"the sentinel containers changed: {container_ids} != {sentinel.container_ids}"
    for container_id in sentinel.container_ids:
        status, health = _container_state(container_id)
        assert status == "running", f"sentinel container {container_id} is {status}"
        assert health in ("healthy", "none"), f"sentinel container {container_id} is {health}"
    names = [project["name"] for project in _ddev_projects()]
    assert sentinel.name in names, f"the sentinel project {sentinel.name} is gone: {names}"


# --------------------------------------------------------------------------
# tests
# --------------------------------------------------------------------------


def test_runtime_e2e_success_is_scored_persisted_and_torn_down(
    cage_image: str,
    sentinel: Sentinel,
    tmp_path: Path,
) -> None:
    """A completed runtime task is scored, persisted and fully torn down."""
    source = _prepare_source_repo("runtime_e2e_change", tmp_path / "source-change")
    manifest = source / "tasks" / "manifest" / "runtime_e2e_change.yaml"
    workdir = tmp_path / "work"
    workdir.mkdir()
    workspace_root = workdir / "workspaces"

    _assert_sentinel_untouched(sentinel)

    try:
        proc = _run_controller(
            workdir,
            manifest,
            cage_image,
            judge_response=JUDGE_RESPONSE,
            parallelism=1,
        )
        assert proc.returncode == 0, f"controller failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

        rows = _read_details(workdir)
        assert len(rows) == 1, f"expected exactly one persisted row, got {len(rows)}"
        row = rows[0]

        assert row["test_id"] == "runtime_e2e_change"
        assert row["pass"] is True, f"row did not pass: {row}"
        assert row["deterministic_score"] == 1.0
        assert row["judge_score"] == 1.0
        assert row["final_score"] == 1.0
        assert row["base_branch"] == "task/runtime_e2e_change"
        assert row["resolved_sha"]

        judge_output = row["judge_output"]
        assert judge_output["deterministic_gate_passed"] is True
        # The judge verdict is parsed and the score recomputed from the
        # criteria: the computed score is 1.0, the judge's own reported
        # score (0.5) is kept for audit only.
        runtime_judge = judge_output["runtime_judge"]
        assert [c["criterion_id"] for c in runtime_judge["criteria"]] == [
            "fixture_note_marker",
            "drupal_bootstrap_ok",
        ]
        assert runtime_judge["overall_score"] == 1.0
        assert runtime_judge["judge_overall_score"] == 0.5

        checks = {check["type"]: check for check in judge_output["checks"]}
        assert checks["grep_file"]["passed"] is True, f"marker check failed: {checks['grep_file']}"
        bootstrap = checks["drush_output_contains"]
        assert bootstrap["passed"] is True, f"bootstrap check failed: {bootstrap}"
        assert checks["path_policy"]["passed"] is True, f"path policy failed: {checks['path_policy']}"

        artifacts = _artifact_dir(workdir, "runtime_e2e_change")
        for name in ("run.log", "checks.json", "metadata.json", "final.diff"):
            assert (artifacts / name).is_file(), f"missing runtime artifact: {name}"
        diff = (artifacts / "final.diff").read_text(encoding="utf-8")
        assert "nichebench-runtime-e2e-marker" in diff

        # --- teardown: the run must not leave its own project or workspace behind ---
        assert not list(workspace_root.glob("*")), "workspace directory was not removed"
        assert not _projects_under(workspace_root), "a DDEV project of this run survived"
        assert not _run_containers(workspace_root), "a container of this run survived"

        _assert_sentinel_untouched(sentinel)
    finally:
        _cleanup_run_resources(workdir)


def test_runtime_e2e_sigint_exits_130_without_persisting_a_row(
    cage_image: str,
    sentinel: Sentinel,
    tmp_path: Path,
) -> None:
    """An interrupted runtime task exits 130 and persists no row for it."""
    source = _prepare_source_repo("runtime_e2e_block", tmp_path / "source-block")
    manifest = source / "tasks" / "manifest" / "runtime_e2e_block.yaml"
    workdir = tmp_path / "work"
    workdir.mkdir()
    workspace_root = workdir / "workspaces"

    _assert_sentinel_untouched(sentinel)

    try:
        proc = _run_controller(
            workdir,
            manifest,
            cage_image,
            interrupt=True,
            parallelism=2,
        )
        assert proc.returncode == 130, (
            f"expected exit code 130 for the interrupted run, got {proc.returncode}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )

        rows = _read_details(workdir)
        assert not rows, f"the interrupted task must not be persisted, got {rows}"
        assert not list(workdir.glob("results/**/details.jsonl")), "the interrupted run wrote a details stream"

        # --- teardown: the interrupted run still cleans up after itself ---
        assert not list(workspace_root.glob("*")), "workspace directory was not removed"
        assert not _projects_under(workspace_root), "a DDEV project of this run survived"
        assert not _run_containers(workspace_root), "a container of this run survived"

        _assert_sentinel_untouched(sentinel)
    finally:
        _cleanup_run_resources(workdir)
