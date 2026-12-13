"""Real subprocess SIGTERM test at the ``Future.result`` completion boundary.

The completion loop catches ``OperationCancelled`` from ``future.result()``
because a work item's own cancellation travels inside its future.  A real
``SIGTERM`` on the main thread raises a *fresh* ``OperationCancelled`` at the
same call site — the future never saw it.  Treating the two alike consumed
the future the signal interrupted (losing its completed result) and swallowed
the interruption itself, so the run finished "normally" with exit code 0.

These tests hold the main thread inside ``Future.result`` at that boundary,
deliver a real ``SIGTERM``, and pin the fixed behaviour: the interruption
propagates (exit code 143) and every result completed before the signal is
still persisted by the interruption drain.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path

CHILD_SCRIPT = """
import sys
import threading
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

from nichebench.execution.cancellation import OperationCancelled, exit_code_for_cancellation
from nichebench.execution.parallel import execute_tests_parallel
from nichebench.execution.result import TestResult

marker_dir = Path(sys.argv[1])
marker_dir.mkdir(parents=True, exist_ok=True)
saved_path = marker_dir / "saved.txt"

# Hold the main thread inside ``Future.result`` at the completion-loop
# boundary: the parent delivers SIGTERM while we sit here, which is exactly
# the call where a signal-raised OperationCancelled used to be mistaken for
# the work item's own cancellation outcome.  Only the first main-thread call
# is gated — the interruption drain calls ``result`` too and must pass
# straight through.
_original_result = Future.result
_held = {"once": False}


def _gated_result(self, *args, **kwargs):
    if threading.current_thread() is threading.main_thread() and not _held["once"]:
        _held["once"] = True
        (marker_dir / "in_result").write_text("yes")
        # Blocks until the SIGTERM handler raises inside this call.
        threading.Event().wait(timeout=30)
    return _original_result(self, *args, **kwargs)


Future.result = _gated_result


def fake_task(test_case, runner=None, trial=0):
    return TestResult("fw", "runtime", test_case, "mut", "judge")


def save(result):
    with saved_path.open("a") as handle:
        handle.write(result.test_case.id + "\\n")


def main():
    cases = [SimpleNamespace(id="alpha"), SimpleNamespace(id="beta")]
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


def test_sigterm_at_the_future_result_boundary_keeps_results_and_exits_143(tmp_path: Path):
    script = tmp_path / "child_future_result.py"
    script.write_text(CHILD_SCRIPT, encoding="utf-8")
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir(parents=True, exist_ok=True)

    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, str(script), str(marker_dir)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert _wait_for_marker(marker_dir / "in_result", 30), "child never reached Future.result"
        # Both work items finished long before the signal; the delay keeps
        # their worker-side token check on the pre-cancellation side of the
        # flip, so their results are the ones that must be preserved.
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=60)
        del stdout
        assert "Traceback" not in stderr, f"child crashed: {stderr}"
        code = proc.returncode
    finally:
        _reap(proc)

    # The signal was raised inside future.result(): it must surface as the
    # run's interruption (exit 143), not be consumed as a per-future outcome.
    assert code == 143
    # Every result completed before the signal survives — the interrupted
    # future included — recorded by the loop or the interruption drain.
    saved = (marker_dir / "saved.txt").read_text(encoding="utf-8").split()
    assert sorted(saved) == ["alpha", "beta"]
