"""Real subprocess signal tests for persistence under interruption.

A child process runs the parallel executor; the parent delivers a real
``SIGINT``/``SIGTERM`` to it and asserts that:

* a signal landing inside the incremental save or the summary callback
  completes that record exactly once before the interruption surfaces,
* an error produced by the interruption itself is never persisted, while
  results completed before the signal are kept,
* a repeated signal during cleanup/drain neither aborts the teardown nor
  changes the exit code of the first one.

Exactly-once is claimed only for signal interruptions: exceptions raised by
the callbacks themselves and ``SIGKILL`` are out of scope.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Tuple

import pytest

CHILD_RECORD_SCRIPT = """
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
hold = sys.argv[3]
marker_dir.mkdir(parents=True, exist_ok=True)
saved_path = marker_dir / "saved.txt"


def fake_task(test_case, runner=None, trial=0):
    if test_case.id == "blocker":
        token = cancellation.current_token()
        while token is not None and not token.cancelled:
            time.sleep(0.02)
        raise OperationCancelled("cancelled")
    return TestResult("fw", "runtime", test_case, "mut", "judge")


def _append(test_case_id):
    with saved_path.open("a") as handle:
        handle.write(test_case_id + "\\n")


def _hold(marker_name):
    (marker_dir / marker_name).write_text("yes")
    # Keep the callback open until the parent confirms the signal arrived:
    # the signal must land inside this callback.
    deadline = time.monotonic() + 30
    while not (marker_dir / "signal_sent").exists() and time.monotonic() < deadline:
        time.sleep(0.02)


def save(result):
    if result.test_case.id == "target" and hold == "save":
        _hold("save_started")
    _append(result.test_case.id)
    if result.test_case.id == "target":
        (marker_dir / "save_done").write_text("yes")


def summary(results):
    if hold == "summary":
        _hold("summary_started")
    (marker_dir / "summary_done").write_text(",".join(r.test_case.id for r in results))


def main():
    cases = [SimpleNamespace(id="target"), SimpleNamespace(id="blocker")]
    try:
        execute_tests_parallel(
            cases,
            fake_task,
            parallelism=parallelism,
            save_callback=save,
            summary_callback=summary,
        )
    except (KeyboardInterrupt, OperationCancelled) as exc:
        sys.exit(exit_code_for_cancellation(exc))
    sys.exit(0)


main()
"""

CHILD_WORKER_ERROR_SCRIPT = """
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from nichebench.execution import cancellation
from nichebench.execution.cancellation import OperationCancelled, exit_code_for_cancellation
from nichebench.execution.parallel import execute_tests_parallel
from nichebench.execution.result import TestResult

marker_dir = Path(sys.argv[1])
marker_dir.mkdir(parents=True, exist_ok=True)
saved_path = marker_dir / "saved.txt"


def fake_task(test_case, runner=None, trial=0):
    token = cancellation.current_token()
    if test_case.id == "flaky":
        # Fails only after the interruption, the way a teardown after a killed
        # subprocess would: this error is caused by the interruption itself.
        while token is not None and not token.cancelled:
            time.sleep(0.02)
        raise RuntimeError("teardown exploded")
    # Legitimate results: they finish and are persisted before any signal.
    return TestResult("fw", "runtime", test_case, "mut", "judge")


def save(result):
    with saved_path.open("a") as handle:
        handle.write(result.test_case.id + "\\n")
    if {"quick_a", "quick_b"} <= set(saved_path.read_text().split()):
        (marker_dir / "quicks_saved").write_text("yes")


def main():
    cases = [
        SimpleNamespace(id="quick_a"),
        SimpleNamespace(id="quick_b"),
        SimpleNamespace(id="flaky"),
    ]
    try:
        execute_tests_parallel(cases, fake_task, parallelism=3, save_callback=save)
    except (KeyboardInterrupt, OperationCancelled) as exc:
        sys.exit(exit_code_for_cancellation(exc))
    sys.exit(0)


main()
"""

CHILD_REPEAT_SCRIPT = """
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from nichebench.execution import cancellation
from nichebench.execution.cancellation import OperationCancelled, exit_code_for_cancellation
from nichebench.execution.parallel import execute_tests_parallel

marker_dir = Path(sys.argv[1])
marker_dir.mkdir(parents=True, exist_ok=True)


def fake_task(test_case, runner=None, trial=0):
    (marker_dir / "started").write_text("yes")
    token = cancellation.current_token()
    while token is not None and not token.cancelled:
        time.sleep(0.02)
    (marker_dir / "teardown_started").write_text("yes")
    # Long teardown: the parent delivers the second signal inside this window,
    # while the main thread is shutting the executor down and draining.
    time.sleep(1.2)
    (marker_dir / "teardown_done").write_text("yes")
    raise OperationCancelled("cancelled")


def main():
    cases = [SimpleNamespace(id="only")]
    try:
        execute_tests_parallel(cases, fake_task, parallelism=2)
    except (KeyboardInterrupt, OperationCancelled) as exc:
        sys.exit(exit_code_for_cancellation(exc))
    sys.exit(0)


main()
"""


def _wait_for_marker(marker: Path, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if marker.exists():
            return True
        time.sleep(0.05)
    return False


def _start_child(tmp_path: Path, script_text: str, name: str, *args: str) -> Tuple[subprocess.Popen, Path]:
    """Write the child script and start it; the caller must reap the process."""
    script = tmp_path / name
    script.write_text(script_text, encoding="utf-8")
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, str(script), str(marker_dir), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc, marker_dir


def _reap(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
        proc.communicate()


def _finish(proc: subprocess.Popen) -> int:
    """Wait for the child and assert it did not crash with a traceback."""
    stdout, stderr = proc.communicate(timeout=60)
    del stdout
    assert "Traceback" not in stderr, f"child crashed: {stderr}"
    return proc.returncode


class TestSignalDuringRecord:
    @pytest.mark.parametrize("signum,expected", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
    @pytest.mark.parametrize("parallelism", [1, 2])
    def test_signal_during_save_finishes_the_record_then_exits(
        self, tmp_path: Path, signum: int, expected: int, parallelism: int
    ):
        proc, markers = _start_child(tmp_path, CHILD_RECORD_SCRIPT, "child_record.py", str(parallelism), "save")
        try:
            assert _wait_for_marker(markers / "save_started"), "child never opened the record"
            proc.send_signal(signum)
            # The signal is delivered while the record is still open.  Give
            # the handler time to run, then release the callback.
            time.sleep(0.3)
            (markers / "signal_sent").write_text("yes")
            code = _finish(proc)
        finally:
            _reap(proc)

        assert code == expected
        # The interrupted record completed — save and summary both ran — and
        # the result was written exactly once.
        assert (markers / "save_done").exists()
        assert (markers / "summary_done").exists()
        assert (markers / "saved.txt").read_text(encoding="utf-8").split() == ["target"]

    @pytest.mark.parametrize("signum,expected", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
    def test_signal_during_summary_finishes_the_record_then_exits(self, tmp_path: Path, signum: int, expected: int):
        proc, markers = _start_child(tmp_path, CHILD_RECORD_SCRIPT, "child_record.py", "2", "summary")
        try:
            assert _wait_for_marker(markers / "summary_started"), "child never reached the summary"
            proc.send_signal(signum)
            time.sleep(0.3)
            (markers / "signal_sent").write_text("yes")
            code = _finish(proc)
        finally:
            _reap(proc)

        assert code == expected
        assert (markers / "summary_done").exists()
        assert (markers / "saved.txt").read_text(encoding="utf-8").split() == ["target"]


class TestInterruptedWorkerError:
    @pytest.mark.parametrize("signum,expected", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
    def test_error_caused_by_the_interruption_is_not_persisted(self, tmp_path: Path, signum: int, expected: int):
        proc, markers = _start_child(tmp_path, CHILD_WORKER_ERROR_SCRIPT, "child_worker_error.py")
        try:
            assert _wait_for_marker(markers / "quicks_saved"), "pre-signal results were never persisted"
            proc.send_signal(signum)
            code = _finish(proc)
        finally:
            _reap(proc)

        assert code == expected
        # The results completed before the signal survive, exactly once; the
        # worker error produced by the interruption itself never becomes a row.
        saved = (markers / "saved.txt").read_text(encoding="utf-8").split()
        assert sorted(saved) == ["quick_a", "quick_b"]


class TestRepeatedSignals:
    @pytest.mark.parametrize(
        "first,second,expected",
        [
            (signal.SIGINT, signal.SIGTERM, 130),
            (signal.SIGTERM, signal.SIGINT, 143),
        ],
    )
    def test_second_signal_during_cleanup_keeps_the_first_exit_code(
        self, tmp_path: Path, first: int, second: int, expected: int
    ):
        proc, markers = _start_child(tmp_path, CHILD_REPEAT_SCRIPT, "child_repeat.py")
        try:
            assert _wait_for_marker(markers / "started"), "child never started the work item"
            proc.send_signal(first)
            assert _wait_for_marker(markers / "teardown_started"), "worker never observed the cancellation"
            # The second signal lands while the main thread is shutting the
            # executor down and draining: it must be suppressed.
            time.sleep(0.15)
            proc.send_signal(second)
            code = _finish(proc)
        finally:
            _reap(proc)

        # The exit code belongs to the first signal, not the second one.
        assert code == expected
        # Cleanup ran to completion despite the second signal.
        assert (markers / "teardown_done").exists()
