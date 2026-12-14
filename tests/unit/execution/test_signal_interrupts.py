"""Real subprocess signal tests for the runtime interrupt safety.

These tests start a child process that runs the parallel executor, deliver a
real ``SIGINT``/``SIGTERM`` to it, and assert that:

* the child exits with the conventional exit code for the signal,
* the running work items observed the cancellation and ran their teardown,
* the queued work item never started,
* the child does not hang waiting for its workers.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

CHILD_SCRIPT = """
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from nichebench.execution import cancellation
from nichebench.execution.cancellation import OperationCancelled, exit_code_for_cancellation
from nichebench.execution.parallel import execute_tests_parallel
from nichebench.execution.result import TestResult

marker_dir = Path(sys.argv[1])
parallelism = int(sys.argv[2])
marker_dir.mkdir(parents=True, exist_ok=True)


def fake_task(test_case, runner=None, trial=0):
    if test_case.id == "queued":
        (marker_dir / "queued_started").write_text("yes")
        return TestResult("fw", "runtime", test_case, "mut", "judge")
    try:
        (marker_dir / ("started_" + test_case.id)).write_text("yes")
        token = cancellation.current_token()
        while token is not None and not token.cancelled:
            time.sleep(0.02)
        (marker_dir / ("torn_down_" + test_case.id)).write_text("yes")
        raise OperationCancelled("cancelled")
    finally:
        # Teardown runs on every exit path, including an interrupt.
        (marker_dir / ("teardown_" + test_case.id)).write_text("yes")


def main():
    cases = [SimpleNamespace(id="a"), SimpleNamespace(id="b"), SimpleNamespace(id="queued")]
    try:
        execute_tests_parallel(cases, fake_task, parallelism=parallelism)
    except (KeyboardInterrupt, OperationCancelled) as exc:
        sys.exit(exit_code_for_cancellation(exc))
    sys.exit(0)


main()
"""


def _write_child(tmp_path: Path) -> Path:
    script = tmp_path / "child_run.py"
    script.write_text(CHILD_SCRIPT, encoding="utf-8")
    return script


def _wait_for_marker(marker: Path, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if marker.exists():
            return True
        time.sleep(0.05)
    return False


def _run_child_and_signal(
    tmp_path: Path,
    signum: int,
    parallelism: int,
    markers_to_wait_for: list[str],
) -> tuple[int, float, Path]:
    """Start the child, wait for it to start working, then signal it."""
    script = _write_child(tmp_path)
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir(parents=True, exist_ok=True)

    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, str(script), str(marker_dir), str(parallelism)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for name in markers_to_wait_for:
            assert _wait_for_marker(marker_dir / name), f"child never reached marker {name}"

        started = time.monotonic()
        # Only the child process is signalled; nothing else is touched.
        proc.send_signal(signum)
        stdout, stderr = proc.communicate(timeout=60)
        elapsed = time.monotonic() - started
        assert "Traceback" not in stderr, f"child crashed: {stderr}"
        return proc.returncode, elapsed, marker_dir
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()


class TestSigint:
    def test_threaded_run_cancels_tears_down_and_skips_queued_work(self, tmp_path: Path):
        code, elapsed, markers = _run_child_and_signal(
            tmp_path,
            signal.SIGINT,
            parallelism=2,
            markers_to_wait_for=["started_a", "started_b"],
        )

        assert code == 130
        # The child did not hang waiting for its workers.
        assert elapsed < 30
        # Both running work items observed the cancellation and tore down.
        assert (markers / "torn_down_a").exists()
        assert (markers / "torn_down_b").exists()
        assert (markers / "teardown_a").exists()
        assert (markers / "teardown_b").exists()
        # The queued work item never started.
        assert not (markers / "queued_started").exists()

    def test_sequential_run_exits_with_the_signal_exit_code(self, tmp_path: Path):
        code, elapsed, markers = _run_child_and_signal(
            tmp_path,
            signal.SIGINT,
            parallelism=1,
            markers_to_wait_for=["started_a"],
        )

        assert code == 130
        assert elapsed < 30
        # The running task tore down and the next task never started.
        assert (markers / "teardown_a").exists()
        assert not (markers / "started_b").exists()
        assert not (markers / "queued_started").exists()


class TestSigterm:
    def test_threaded_run_cancels_tears_down_and_skips_queued_work(self, tmp_path: Path):
        code, elapsed, markers = _run_child_and_signal(
            tmp_path,
            signal.SIGTERM,
            parallelism=2,
            markers_to_wait_for=["started_a", "started_b"],
        )

        assert code == 143
        assert elapsed < 30
        assert (markers / "torn_down_a").exists()
        assert (markers / "torn_down_b").exists()
        assert (markers / "teardown_a").exists()
        assert (markers / "teardown_b").exists()
        assert not (markers / "queued_started").exists()

    def test_sequential_run_exits_with_the_signal_exit_code(self, tmp_path: Path):
        code, elapsed, markers = _run_child_and_signal(
            tmp_path,
            signal.SIGTERM,
            parallelism=1,
            markers_to_wait_for=["started_a"],
        )

        assert code == 143
        assert elapsed < 30
        assert (markers / "teardown_a").exists()
        assert not (markers / "started_b").exists()
        assert not (markers / "queued_started").exists()


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_signal_does_not_leave_the_child_running(tmp_path: Path, signum: int):
    """The child must be gone once the signal was delivered."""
    _run_child_and_signal(
        tmp_path,
        signum,
        parallelism=2,
        markers_to_wait_for=["started_a", "started_b"],
    )
    leftovers = list(tmp_path.glob("markers/queued_started"))
    assert leftovers == []
