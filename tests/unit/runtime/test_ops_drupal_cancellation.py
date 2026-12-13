"""Unit tests for the cancellation-aware drush command runner.

``_make_run_command`` historically used ``subprocess.run``, which blocks for
the whole hard timeout: a cancelled run could not stop a live drush/ddev
command, so ``executor.shutdown(wait=True)`` could hang on it.  When the
calling thread is bound to a cancellable run (the parallel executor binds
the scope to its workers), the command now runs through ``Popen`` and polls
the bound token instead.

These tests pin the contract of that path:

* a cancelled run terminates and reaps the process it started, promptly;
* a pre-cancelled token never starts the command at all;
* a real interrupt (SIGINT) stops the child and keeps its partial output;
* a real signal parked at the spawn boundary still stops the child;
* ``subprocess.TimeoutExpired`` still propagates with cmd/timeout intact;
* the result dicts (stdout/stderr/returncode/messages) are unchanged;
* processes the runner does not own are never signalled.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

import pytest

from nichebench.execution.cancellation import (
    CancellationScope,
    OperationCancelled,
    clear_current_scope,
    set_current_scope,
)
from nichebench.execution.runtime.scoring import ops_drupal

# A long sleep in place of a real drush command: the tests assert that
# cancellation/timeout stop it far earlier than its own duration.
_LONG_SLEEP = "import time; time.sleep(30)"


@pytest.fixture
def bound_scope() -> Iterator[CancellationScope]:
    """Bind a cancellable run's scope to the test thread (as workers do)."""
    scope = CancellationScope()
    set_current_scope(scope)
    yield scope
    clear_current_scope()


def test_cancel_terminates_and_reaps_the_owned_child(tmp_path: Path, bound_scope: CancellationScope) -> None:
    runner = ops_drupal._make_run_command(tmp_path, 30)
    timer = threading.Timer(0.3, lambda: bound_scope.cancel("test-cancel"))
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(OperationCancelled) as caught:
            runner([sys.executable, "-c", _LONG_SLEEP])
        elapsed = time.monotonic() - started
    finally:
        timer.cancel()
    # The 30 s child was stopped on cancellation, not after its own timeout.
    assert elapsed < 10
    assert caught.value.reason == "test-cancel"


def test_cancel_keeps_the_partial_output_for_the_run_log(tmp_path: Path, bound_scope: CancellationScope) -> None:
    runner = ops_drupal._make_run_command(tmp_path, 30)
    timer = threading.Timer(0.4, lambda: bound_scope.cancel("stop"))
    timer.start()
    try:
        with pytest.raises(OperationCancelled) as caught:
            runner(
                [
                    sys.executable,
                    "-c",
                    "import sys, time; print('partial-marker', flush=True); time.sleep(30)",
                ]
            )
    finally:
        timer.cancel()
    assert "partial-marker" in caught.value.partial_stdout


def test_a_cancelled_token_never_starts_the_command(tmp_path: Path, bound_scope: CancellationScope) -> None:
    marker = tmp_path / "started.txt"
    runner = ops_drupal._make_run_command(tmp_path, 30)
    bound_scope.cancel("already-cancelled")
    with pytest.raises(OperationCancelled) as caught:
        runner([sys.executable, "-c", f"open({str(marker)!r}, 'w').write('yes')"])
    assert caught.value.reason == "already-cancelled"
    assert not marker.exists()


def test_a_real_interrupt_stops_the_child_and_propagates(tmp_path: Path) -> None:
    """SIGINT landing mid-command kills the child instead of outwaiting it."""
    scope = CancellationScope()
    runner = ops_drupal._make_run_command(tmp_path, 30)
    with scope:
        set_current_scope(scope)
        try:
            timer = threading.Timer(0.3, lambda: os.kill(os.getpid(), signal.SIGINT))
            timer.start()
            started = time.monotonic()
            try:
                with pytest.raises(KeyboardInterrupt) as caught:
                    runner([sys.executable, "-c", _LONG_SLEEP])
                elapsed = time.monotonic() - started
            finally:
                timer.cancel()
        finally:
            clear_current_scope()
    assert elapsed < 10
    # The partial output is attached so the run log can still show it.
    assert isinstance(getattr(caught.value, "partial_stdout", None), str)


def test_timeout_still_propagates_with_a_bound_token(tmp_path: Path, bound_scope: CancellationScope) -> None:
    runner = ops_drupal._make_run_command(tmp_path, 1)
    cmd = [sys.executable, "-c", _LONG_SLEEP]
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        runner(cmd)
    elapsed = time.monotonic() - started
    assert caught.value.cmd == cmd
    assert caught.value.timeout == 1
    # Killed and reaped at the deadline — not left running for 30 s.
    assert 1 <= elapsed < 10


def test_success_result_dict_is_unchanged_with_a_bound_token(tmp_path: Path, bound_scope: CancellationScope) -> None:
    runner = ops_drupal._make_run_command(tmp_path, 30)
    result = runner([sys.executable, "-c", "import sys; print('out-line'); print('err-line', file=sys.stderr)"])
    assert result == {
        "passed": True,
        "message": "out-line\n",
        "stdout": "out-line\n",
        "stderr": "err-line\n",
        "returncode": 0,
    }


def test_failed_command_result_dict_is_unchanged_with_a_bound_token(
    tmp_path: Path, bound_scope: CancellationScope
) -> None:
    runner = ops_drupal._make_run_command(tmp_path, 30)
    result = runner([sys.executable, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(3)"])
    assert result == {
        "passed": False,
        "message": "Command failed: boom\n",
        "stdout": "",
        "stderr": "boom\n",
        "returncode": 3,
    }


def test_missing_binary_keeps_the_127_envelope_with_a_bound_token(
    tmp_path: Path, bound_scope: CancellationScope
) -> None:
    runner = ops_drupal._make_run_command(tmp_path, 30)
    result = runner(["nichebench-definitely-not-a-real-binary"])
    assert result == {
        "passed": False,
        "message": "ddev command not found",
        "stdout": "",
        "stderr": "ddev command not found",
        "returncode": 127,
    }


def test_cancellation_never_signals_a_process_it_does_not_own(tmp_path: Path, bound_scope: CancellationScope) -> None:
    # An unrelated process running alongside the command must survive the
    # cancellation: only the child this runner started may be signalled.
    sentinel = subprocess.Popen([sys.executable, "-c", _LONG_SLEEP])  # noqa: S603 - fixed argv, no shell
    try:
        runner = ops_drupal._make_run_command(tmp_path, 30)
        timer = threading.Timer(0.3, lambda: bound_scope.cancel("stop"))
        timer.start()
        try:
            with pytest.raises(OperationCancelled):
                runner([sys.executable, "-c", _LONG_SLEEP])
        finally:
            timer.cancel()
        # Give any stray signal time to land before asserting.
        time.sleep(0.2)
        assert sentinel.poll() is None
    finally:
        sentinel.kill()
        sentinel.communicate()


def test_operation_layer_propagates_the_cancellation(tmp_path: Path, bound_scope: CancellationScope) -> None:
    # The drush ops must not translate a cancellation into a scored
    # failed-check dict: it propagates as ``OperationCancelled`` all the way
    # to the runtime flow's interruption handler.
    bound_scope.cancel("stop")
    with pytest.raises(OperationCancelled):
        ops_drupal.op_drush_status_field(tmp_path, ["ddev", "drush"], 30, {"field": "f", "matches": "x"})


@pytest.mark.parametrize(
    "signum,expected_exc",
    [(signal.SIGINT, KeyboardInterrupt), (signal.SIGTERM, OperationCancelled)],
)
def test_a_signal_at_the_spawn_boundary_still_stops_the_child(
    tmp_path: Path,
    signum: int,
    expected_exc: type[BaseException],
) -> None:
    """A signal parked across the spawn must reap the child, not leak it.

    The signal is delivered right after ``Popen`` returned the handle but
    before the deferral region exits — the exact window where the parked
    exception could unwind past the cleanup and orphan the child.  The
    parked signal raises at the region exit; the cleanup must still stop
    and reap the process this runner started.
    """
    scope = CancellationScope()
    spawned: list[Any] = []
    real_popen = subprocess.Popen

    def _popen_signalling_return(*args: Any, **kwargs: Any) -> Any:
        proc = real_popen(*args, **kwargs)
        spawned.append(proc)
        # Deliver inside the spawn deferral region: the handler parks the
        # exception, which then raises only when the region exits.
        os.kill(os.getpid(), signum)
        # Let the handler run while the region is still open (PEP 475:
        # the handler executes during this sleep).
        time.sleep(0.1)
        return proc

    with patch(
        "nichebench.execution.runtime.scoring.ops_drupal.subprocess.Popen",
        side_effect=_popen_signalling_return,
    ):
        runner = ops_drupal._make_run_command(tmp_path, 30)
        with scope:
            set_current_scope(scope)
            try:
                with pytest.raises(expected_exc):
                    runner([sys.executable, "-c", _LONG_SLEEP])
            finally:
                clear_current_scope()

    assert len(spawned) == 1, "the child never spawned"
    child = spawned[0]
    try:
        # The cleanup reaped the child before the exception propagated: a
        # leak would leave it sleeping for its full 30 s timeout.
        assert child.poll() is not None, "spawn-boundary signal leaked the child"
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate()


def test_a_signal_during_a_failed_spawn_still_surfaces_the_signal(tmp_path: Path) -> None:
    """A signal parked while the spawn fails wins over the 127 envelope.

    No handle was ever bound, so there is no child to reap — the cleanup
    must skip it instead of crashing, and the interruption must surface.
    """
    scope = CancellationScope()

    def _popen_fails_after_signal(*args: Any, **kwargs: Any) -> Any:
        os.kill(os.getpid(), signal.SIGTERM)
        # Handler runs (and parks the signal) while the deferral is open.
        time.sleep(0.1)
        raise FileNotFoundError("no such binary")

    with patch(
        "nichebench.execution.runtime.scoring.ops_drupal.subprocess.Popen",
        side_effect=_popen_fails_after_signal,
    ):
        runner = ops_drupal._make_run_command(tmp_path, 30)
        with scope:
            set_current_scope(scope)
            try:
                with pytest.raises(OperationCancelled, match="SIGTERM"):
                    runner(["nichebench-definitely-not-a-real-binary"])
            finally:
                clear_current_scope()
