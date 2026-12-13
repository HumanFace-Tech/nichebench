"""Real subprocess signal tests for runtime-flow finalisation safety.

A child process runs ``execute_runtime_test``; the parent delivers real
signals while the finalisation sequence (capture → capture reference → stage
cleanup → workspace teardown → trace attach) is running.  The sequence must:

* run to completion despite a signal — a cleanup that started never stops
  halfway,
* keep the exit code of the signal that actually aborted the run.

Two timings are covered:

* the signal lands *while the run is already unwinding* (``mode="stage"``:
  inside the agent stage, ``mode="slot"``: during the host-slot wait) and a
  *second* signal arrives during the finalisation — the exit code must stay
  that of the first signal (130/143), never the second one;
* the *first* signal lands *during* the finalisation of an otherwise normal
  run (``mode="normal"``) or of the catastrophic-failure shortcut's early
  return (``mode="shortcut"``) — nothing is unwinding yet, so the signal must
  not be swallowed: the sequence still finishes and the exit code is 130/143
  instead of a completed run.
"""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Tuple

import pytest

CHILD_SCRIPT = '''
import contextlib
import importlib
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from nichebench.core import datamodel
from nichebench.execution import cancellation, orchestrator
from nichebench.execution.cancellation import (
    CancellationScope,
    OperationCancelled,
    exit_code_for_cancellation,
)
from nichebench.execution.runtime import concurrency

marker_dir = Path(sys.argv[1])
mode = sys.argv[2]
marker_dir.mkdir(parents=True, exist_ok=True)
os.environ[concurrency.SLOT_DIR_ENV_VAR] = str(marker_dir / "slots")

cleanup_module = importlib.import_module("nichebench.execution.runtime.executor.cleanup")
FINALISATION_STEPS = (
    "finalize_capture",
    "attach_capture_reference",
    "stage_cleanup",
    "cleanup_workspace",
    "finalize_and_attach_trace",
)
original_steps = {name: getattr(cleanup_module, name) for name in FINALISATION_STEPS}
original_slots = concurrency.runtime_host_slots


def finalisation_step(name, slow=False):
    original = original_steps[name]

    def step(*args, **kwargs):
        with (marker_dir / "finalisation.log").open("a") as handle:
            handle.write(name + "\\n")
        if slow:
            # Keep the sequence open until the parent confirms the signal it
            # wants to land inside this step was delivered.
            deadline = time.monotonic() + 30
            while not (marker_dir / "signal_sent").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.5)
        return original(*args, **kwargs)

    return step


def make_executor(runtime_config):
    mut_cfg = {"provider": "groq", "model": "test-model", "parameters": {}}
    judge_cfg = {"provider": "openai", "model": "gpt-5", "parameters": {}}
    network_cfg = {"timeout": 30, "retry_attempts": 1, "retry_delay": 1}
    with (
        patch("nichebench.execution.orchestrator.get_config") as mock_config,
        patch.object(orchestrator.TestExecutor, "_load_system_prompt", return_value=None),
        patch.object(orchestrator.TestExecutor, "_load_judge_system_prompt", return_value=None),
    ):
        mock_config.return_value.get_evaluation_config.return_value = runtime_config
        mock_config.return_value.get_model_string.side_effect = lambda cfg: f"{cfg['provider']}/{cfg['model']}"
        return orchestrator.TestExecutor(
            framework="drupal_runtime",
            category="runtime",
            mut_config=mut_cfg,
            judge_config=judge_cfg,
            network_config=network_cfg,
        )


def runtime_case():
    return datamodel.TestCaseSpec(
        id="runtime_signal",
        type="runtime",
        raw={"checks": [], "llm_judge": {"checklist": []}},
        prompt="Do the runtime task",
    )


def agent_stage(**_kwargs):
    """Stand in for the cage run; the shape depends on the mode under test."""
    if mode in ("stage", "slot"):
        # The first signal must land inside the agent stage, so the run is
        # already unwinding when the finalisation starts.
        (marker_dir / "agent_running").write_text("yes")
        while True:
            time.sleep(0.02)
    if mode == "shortcut":
        # A watchdog crash makes the flow short-circuit and ``return`` right
        # after the agent stage: the finalisation runs from that early return.
        return ("agent output", "prompt", "[WATCHDOG:stop-idle]", {}, "image", None, None)
    # Ordinary successful run: the flow reaches the finalisation from the
    # stage body's ``finally`` with nothing in flight.
    return ("agent output", "prompt", "finished with $ ls", {}, "image", None, None)


def hold_slot():
    with original_slots(1, timeout_seconds=3600):
        (marker_dir / "slot_held").write_text("yes")
        time.sleep(3600)


def main():
    config = {"runtime_mode": "cage", "runtime_enable_review_nudge": False}
    if mode == "slot":
        config["runtime_max_concurrent_projects"] = 1
        threading.Thread(target=hold_slot, daemon=True).start()
        deadline = time.monotonic() + 30
        while not (marker_dir / "slot_held").exists() and time.monotonic() < deadline:
            time.sleep(0.02)

    executor = make_executor(config)
    scope = CancellationScope()
    cancellation.set_current_scope(scope)

    patchers = [
        patch.object(executor, "_run_runtime_preflight_host", return_value=[]),
        patch.object(executor, "_run_runtime_preflight_workspace", return_value=[]),
        patch.object(executor, "_inject_task_markdown"),
        patch.object(executor, "_load_runtime_checks", return_value=[]),
        patch.object(executor, "_run_container_runtime_task_with_retry", side_effect=agent_stage),
    ]
    scorer_patcher = patch("nichebench.execution.orchestrator.RuntimeScorer")
    for name in FINALISATION_STEPS:
        patchers.append(
            patch(
                f"nichebench.execution.runtime.executor.cleanup.{name}",
                side_effect=finalisation_step(name, slow=(name == "cleanup_workspace")),
            )
        )
    if mode == "slot":

        @contextlib.contextmanager
        def spy_slots(*args, **kwargs):
            # Marks the moment the flow starts waiting for a host slot.
            (marker_dir / "slot_wait_started").write_text("yes")
            with original_slots(*args, **kwargs) as slots:
                yield slots

        patchers.append(patch("nichebench.execution.runtime.concurrency.runtime_host_slots", spy_slots))

    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(scope)
            for patcher in patchers:
                stack.enter_context(patcher)
            scorer_cls = stack.enter_context(scorer_patcher)
            # Stub the deterministic checks and the hybrid score so a normal
            # run reaches the finalisation without Docker or a real scorer.
            scorer = scorer_cls.return_value
            scorer.run_deterministic_checks.return_value = []
            scorer.compute_hybrid_score.return_value = SimpleNamespace(
                deterministic_score=1.0,
                judge_score=None,
                final_score=1.0,
                passed=True,
            )
            executor.execute_runtime_test(runtime_case())
    except (KeyboardInterrupt, OperationCancelled) as exc:
        sys.exit(exit_code_for_cancellation(exc))
    sys.exit(0)


main()
'''


def _start_child(tmp_path: Path, mode: str) -> Tuple[subprocess.Popen, Path]:
    """Write the child script and start it; the caller must reap the process."""
    script = tmp_path / f"child_flow_{mode}.py"
    script.write_text(CHILD_SCRIPT, encoding="utf-8")
    marker_dir = tmp_path / "markers"
    marker_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [sys.executable, str(script), str(marker_dir), mode],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc, marker_dir


def _reap(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
        proc.communicate()


def _wait_for_marker(marker: Path, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if marker.exists():
            return True
        time.sleep(0.05)
    return False


def _wait_for_log_line(log: Path, line: str, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log.exists() and line in log.read_text(encoding="utf-8").split():
            return True
        time.sleep(0.05)
    return False


class TestSecondSignalDuringFinalisation:
    @pytest.mark.parametrize(
        "first,second,expected",
        [
            (signal.SIGINT, signal.SIGTERM, 130),
            (signal.SIGTERM, signal.SIGINT, 143),
        ],
    )
    @pytest.mark.parametrize("mode", ["stage", "slot"])
    def test_second_signal_never_aborts_the_finalisation_sequence(
        self, tmp_path: Path, first: int, second: int, expected: int, mode: str
    ):
        proc, markers = _start_child(tmp_path, mode)
        log = markers / "finalisation.log"
        try:
            if mode == "stage":
                # The first signal lands inside the agent stage, so the
                # finalisation runs from the stage body's ``finally``.
                assert _wait_for_marker(markers / "agent_running"), "child never reached the agent stage"
            else:
                # The first signal lands while the flow waits for a host
                # slot, so the finalisation runs from the outer handler.
                assert _wait_for_marker(markers / "slot_wait_started"), "child never started waiting for a slot"
                time.sleep(0.3)
            proc.send_signal(first)
            # The second signal must land inside the cleanup step: wait until
            # the sequence is open in ``cleanup_workspace`` before sending it.
            assert _wait_for_log_line(log, "cleanup_workspace"), "finalisation never reached the workspace teardown"
            proc.send_signal(second)
            (markers / "signal_sent").write_text("yes")
            stdout, stderr = proc.communicate(timeout=60)
            del stdout
            assert "Traceback" not in stderr, f"child crashed: {stderr}"
            code = proc.returncode
        finally:
            _reap(proc)

        # The complete cleanup sequence ran, in order, despite the second
        # signal — no step was skipped and nothing ran twice.
        assert log.read_text(encoding="utf-8").split() == [
            "finalize_capture",
            "attach_capture_reference",
            "stage_cleanup",
            "cleanup_workspace",
            "finalize_and_attach_trace",
        ]
        # The exit code belongs to the first signal, not the second one.
        assert code == expected


class TestFirstSignalDuringFinalisation:
    """The very first signal lands while the finalisation sequence runs.

    Nothing is unwinding yet — the run would otherwise complete — so the
    signal must not be parked and dropped: the sequence still finishes, and
    the process exits with the code of that signal instead of reporting a
    completed run.
    """

    @pytest.mark.parametrize(
        "first,expected",
        [
            (signal.SIGINT, 130),
            (signal.SIGTERM, 143),
        ],
    )
    @pytest.mark.parametrize("mode", ["normal", "shortcut"])
    def test_first_signal_during_finalisation_keeps_its_exit_code(
        self, tmp_path: Path, first: int, expected: int, mode: str
    ):
        proc, markers = _start_child(tmp_path, mode)
        log = markers / "finalisation.log"
        try:
            # Wait until the sequence is open in ``cleanup_workspace``, then
            # deliver the first (and only) signal from inside it.
            assert _wait_for_log_line(log, "cleanup_workspace"), "finalisation never reached the workspace teardown"
            proc.send_signal(first)
            (markers / "signal_sent").write_text("yes")
            stdout, stderr = proc.communicate(timeout=60)
            del stdout
            assert "Traceback" not in stderr, f"child crashed: {stderr}"
            code = proc.returncode
        finally:
            _reap(proc)

        # The interruption landed mid-sequence but the sequence still ran to
        # completion, exactly once and in order.
        assert log.read_text(encoding="utf-8").split() == [
            "finalize_capture",
            "attach_capture_reference",
            "stage_cleanup",
            "cleanup_workspace",
            "finalize_and_attach_trace",
        ]
        # The signal was not swallowed: the exit code is the signal's, not a
        # completed run (0) and not the token check's cancellation (143).
        assert code == expected
