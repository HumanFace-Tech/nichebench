"""Real subprocess signal test for the parallel submission window.

``execute_tests_parallel`` submits one future per work item before the
completion loop starts.  A signal landing inside that window must not lose
the futures already handed to the executor: every future is registered
together with its submission under a signal-deferral region, and the
interruption handler drains the registered, finished futures so their
results are persisted exactly as the completion loop would have done.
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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from nichebench.execution.cancellation import OperationCancelled, exit_code_for_cancellation
from nichebench.execution.parallel import execute_tests_parallel
from nichebench.execution.result import TestResult

marker_dir = Path(sys.argv[1])
count = int(sys.argv[2])
marker_dir.mkdir(parents=True, exist_ok=True)
saved_path = marker_dir / "saved.txt"

# Widen the submission window: without it the whole futures mapping is built
# in microseconds and the signal could never land between executor.submit and
# the completion loop.
original_submit = ThreadPoolExecutor.submit


def slow_submit(self, *args, **kwargs):
    time.sleep(0.08)
    return original_submit(self, *args, **kwargs)


ThreadPoolExecutor.submit = slow_submit


def fake_task(test_case, runner=None, trial=0):
    (marker_dir / ("started_" + test_case.id)).write_text("yes")
    return TestResult("fw", "runtime", test_case, "mut", "judge")


def save(result):
    with saved_path.open("a") as handle:
        handle.write(result.test_case.id + "\\n")


def main():
    cases = [SimpleNamespace(id=f"t{i}") for i in range(count)]
    try:
        execute_tests_parallel(cases, fake_task, parallelism=2, save_callback=save)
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
        time.sleep(0.02)
    return False


def _reap(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
        proc.communicate()


@pytest.mark.parametrize("signum,expected", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_signal_during_submission_drains_the_registered_futures(tmp_path: Path, signum: int, expected: int):
    """A signal between ``executor.submit`` and the loop must not lose results."""
    # 50 work items x 0.08 s of submission sleep: the signal is sent as soon
    # as the first task starts (~0.08 s), far inside the 4 s submission
    # window, even if the parent process is briefly descheduled.
    script = tmp_path / "child_submit.py"
    script.write_text(CHILD_SCRIPT, encoding="utf-8")
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir(parents=True, exist_ok=True)

    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, str(script), str(marker_dir), "50"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert _wait_for_marker(marker_dir / "started_t0"), "child never started the first work item"
        proc.send_signal(signum)
        stdout, stderr = proc.communicate(timeout=60)
        del stdout
        assert "Traceback" not in stderr, f"child crashed: {stderr}"
        code = proc.returncode
    finally:
        _reap(proc)

    # The interruption keeps the exit code of the signal that caused it.
    assert code == expected
    # The futures finished before the signal were registered as they were
    # submitted, so the interruption drain persisted their results instead of
    # dropping them with the aborted submission loop.
    saved_path = marker_dir / "saved.txt"
    saved = saved_path.read_text(encoding="utf-8").split() if saved_path.exists() else []
    assert "t0" in saved
