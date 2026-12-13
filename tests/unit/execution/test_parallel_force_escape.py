"""Real subprocess signal test for the force escape from a stuck cleanup.

``execute_tests_parallel`` absorbs repeated signals during the interruption
cleanup so teardown and the result drain finish and the first signal keeps
the exit code.  That suppression used to be absolute: a worker blocked in an
uninterruptible call made ``executor.shutdown(wait=True)`` unbounded, and
every further SIGINT/SIGTERM was swallowed — the user could never get out.

These tests pin the bounded behaviour: once the grace window has elapsed
(the child shrinks it to zero), an explicit extra signal raises instead of
being swallowed, the main thread escapes the wait immediately (far before a
blocked worker would finish), the run still persists what it can, and the
exit code stays that of the escaping signal.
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

import nichebench.execution.parallel as parallel
from nichebench.execution import cancellation
from nichebench.execution.cancellation import OperationCancelled, exit_code_for_cancellation
from nichebench.execution.parallel import execute_tests_parallel

marker_dir = Path(sys.argv[1])
marker_dir.mkdir(parents=True, exist_ok=True)

# Shrink the cleanup grace window to zero so the second signal arrives after
# it: the force escape must then fire without waiting out the real default.
parallel._CLEANUP_SIGNAL_GRACE_SECONDS = 0.0


def fake_task(test_case, runner=None, trial=0):
    (marker_dir / "started").write_text("yes")
    token = cancellation.current_token()
    while token is not None and not token.cancelled:
        time.sleep(0.02)
    (marker_dir / "cancel_seen").write_text("yes")
    # Simulate a stage blocked in an uninterruptible call: it ignores the
    # token, so executor.shutdown(wait=True) cannot finish on its own for
    # several seconds.  The escape must surface long before this returns.
    time.sleep(6)
    raise OperationCancelled("cancelled")


def main():
    try:
        execute_tests_parallel([SimpleNamespace(id="stuck")], fake_task, parallelism=2)
    except (KeyboardInterrupt, OperationCancelled) as exc:
        (marker_dir / "escaped").write_text(str(exit_code_for_cancellation(exc)))
        sys.exit(exit_code_for_cancellation(exc))
    sys.exit(0)


main()
"""


def _wait_for_marker(marker: Path, timeout: float) -> bool:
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


def _finish(proc: subprocess.Popen) -> int:
    """Wait for the child and assert it did not crash with a traceback."""
    _stdout, stderr = proc.communicate(timeout=60)
    del _stdout
    assert "Traceback" not in stderr, f"child crashed: {stderr}"
    return proc.returncode


@pytest.mark.parametrize(
    "signum,expected",
    [
        (signal.SIGINT, 130),
        (signal.SIGTERM, 143),
    ],
)
def test_a_signal_after_the_grace_window_escapes_a_stuck_shutdown(tmp_path: Path, signum: int, expected: int):
    script = tmp_path / "child_escape.py"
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
        assert _wait_for_marker(marker_dir / "started", 30), "child never started the work item"
        proc.send_signal(signum)
        assert _wait_for_marker(marker_dir / "cancel_seen", 30), "worker never observed the cancellation"
        # Let the main thread reach the interrupt handler's cleanup (it gets
        # there within microseconds of the token flip) before the escape
        # signal, so it definitely lands inside the suppression window.
        time.sleep(0.3)
        assert not (marker_dir / "escaped").exists(), "child already finished before the escape signal"

        escaped_before = time.monotonic()
        proc.send_signal(signum)
        # The escape must surface while the blocked worker is still sleeping
        # its 6 s: without it, this marker only appears after the shutdown
        # wait finishes (>= 6 s) and the wait times out here.
        assert _wait_for_marker(marker_dir / "escaped", 4.0), (
            "no force escape: the cleanup swallowed the extra signal " "and blocked until the stuck worker finished"
        )
        escape_latency = time.monotonic() - escaped_before
        # Far below the 6 s the blocked worker still needed: proof the main
        # thread left executor.shutdown(wait=True) instead of outwaiting it.
        assert escape_latency < 4.0

        code = _finish(proc)
    finally:
        _reap(proc)

    # The exit code belongs to the escaping signal.
    assert code == expected
    # The interruption path still ran its best-effort drain without crashing.
    assert (marker_dir / "escaped").read_text(encoding="utf-8") == str(expected)
