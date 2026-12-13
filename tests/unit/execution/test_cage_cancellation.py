"""Unit tests for the cancellation behaviour of the cage execution path."""

from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from nichebench.core import datamodel
from nichebench.core.profiles import resolve_profile
from nichebench.execution import cancellation, orchestrator
from nichebench.execution.cancellation import CancellationScope, OperationCancelled
from nichebench.execution.runtime.cage.mixin import _run_cage_command


def _make_executor(runtime_config: dict | None = None) -> orchestrator.TestExecutor:
    """Build a minimal runtime executor (no network, no docker)."""
    mut_cfg = {"provider": "groq", "model": "test-model", "parameters": {}}
    judge_cfg = {"provider": "openai", "model": "gpt-5", "parameters": {}}
    network_cfg = {"timeout": 30, "retry_attempts": 1, "retry_delay": 1}
    eval_cfg = {"runtime_watchdog_enable": False, **(runtime_config or {})}

    with (
        patch("nichebench.execution.orchestrator.get_config") as mock_config,
        patch.object(orchestrator.TestExecutor, "_load_system_prompt", return_value=None),
        patch.object(orchestrator.TestExecutor, "_load_judge_system_prompt", return_value=None),
    ):
        mock_config.return_value.get_evaluation_config.return_value = eval_cfg
        mock_config.return_value.get_mut_config.return_value = mut_cfg
        mock_config.return_value.get_model_string.side_effect = lambda cfg: f"{cfg['provider']}/{cfg['model']}"
        return orchestrator.TestExecutor(
            framework="drupal_runtime",
            category="runtime",
            mut_config=mut_cfg,
            judge_config=judge_cfg,
            network_config=network_cfg,
        )


def _fire_signal_after_spawn(
    spawned: threading.Event,
    stop: threading.Event,
    signum: int,
    delay: float = 0.1,
) -> None:
    """Deliver a real ``signum`` to this process once a child has spawned.

    Waits at most 10s for the spawn.  ``stop`` (set in the test's teardown)
    suppresses a signal that would otherwise land after the run already ended
    and the handlers were restored.
    """
    deadline = time.monotonic() + 10
    while not spawned.is_set():
        if stop.is_set() or time.monotonic() > deadline:
            return
        time.sleep(0.01)
    time.sleep(delay)
    if not stop.is_set():
        os.kill(os.getpid(), signum)


class TestRunCageCommand:
    def test_without_token_uses_the_plain_run_path(self):
        stdout, stderr, returncode = _run_cage_command(
            [sys.executable, "-c", "print('hello')"],
            timeout_seconds=30,
        )
        assert stdout.strip() == "hello"
        assert stderr == ""
        assert returncode == 0

    def test_non_zero_exit_is_reported(self):
        stdout, stderr, returncode = _run_cage_command(
            [sys.executable, "-c", "import sys; sys.stderr.write('bad'); sys.exit(3)"],
            timeout_seconds=30,
        )
        assert returncode == 3
        assert stderr.strip() == "bad"
        assert stdout == ""

    def test_timeout_raises_timeout_expired(self):
        with pytest.raises(subprocess.TimeoutExpired):
            _run_cage_command([sys.executable, "-c", "import time; time.sleep(30)"], timeout_seconds=0.5)

    def test_cancellation_stops_the_child_and_raises(self):
        scope = CancellationScope()
        threading.Timer(0.3, lambda: scope.cancel("test-cancellation")).start()

        started = time.monotonic()
        with pytest.raises(OperationCancelled):
            _run_cage_command(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                timeout_seconds=30,
                token=scope.token,
            )
        elapsed = time.monotonic() - started
        # The child was stopped instead of running until the hard timeout.
        assert elapsed < 10
        assert scope.token.cancelled

    def test_cancellation_before_the_start_never_runs_the_command(self):
        scope = CancellationScope()
        scope.cancel("test-cancellation")
        with pytest.raises(OperationCancelled):
            _run_cage_command(
                [sys.executable, "-c", "print('should not run')"],
                timeout_seconds=30,
                token=scope.token,
            )

    def test_real_sigterm_stops_the_child_instead_of_orphaning_it(self):
        """A real SIGTERM raises OperationCancelled — but must still stop the child."""
        scope = CancellationScope()
        spawned: List[subprocess.Popen] = []
        spawned_event = threading.Event()
        stop = threading.Event()
        real_popen = subprocess.Popen

        def _capturing_popen(*args: Any, **kwargs: Any) -> subprocess.Popen:
            proc = real_popen(*args, **kwargs)
            spawned.append(proc)
            spawned_event.set()
            return proc

        firer = threading.Thread(
            target=_fire_signal_after_spawn, args=(spawned_event, stop, signal.SIGTERM), daemon=True
        )
        try:
            scope.install_signal_handlers()
            cancellation.set_current_scope(scope)
            firer.start()
            with (
                patch("nichebench.execution.runtime.cage.mixin.subprocess.Popen", side_effect=_capturing_popen),
                pytest.raises(OperationCancelled, match="SIGTERM"),
            ):
                _run_cage_command(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    timeout_seconds=30,
                    token=scope.token,
                )
        finally:
            stop.set()
            firer.join(timeout=10)
            scope.restore_signal_handlers()
            cancellation.clear_current_scope()

        assert spawned, "the child never spawned"
        child = spawned[0]
        try:
            # The signal-raised cancellation stopped and reaped the child
            # instead of raising past it and leaving it sleeping.
            assert child.poll() is not None
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()

    def test_signal_at_popen_return_stops_the_spawned_child(self):
        """A signal inside ``Popen`` (before the handle is bound) must not orphan the child."""
        scope = CancellationScope()
        spawned: List[subprocess.Popen] = []
        real_popen = subprocess.Popen

        def _popen_signalling_return(*args: Any, **kwargs: Any) -> subprocess.Popen:
            proc = real_popen(*args, **kwargs)
            spawned.append(proc)
            # Land exactly in the spawn window: the handler runs before this
            # wrapper returns, so without deferral ``proc = ...`` never stores
            # the handle and cleanup cannot reach the child.
            os.kill(os.getpid(), signal.SIGTERM)
            return proc

        try:
            scope.install_signal_handlers()
            cancellation.set_current_scope(scope)
            with (
                patch(
                    "nichebench.execution.runtime.cage.mixin.subprocess.Popen",
                    side_effect=_popen_signalling_return,
                ),
                pytest.raises(OperationCancelled, match="SIGTERM"),
            ):
                _run_cage_command(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    timeout_seconds=30,
                    token=scope.token,
                )
        finally:
            scope.restore_signal_handlers()
            cancellation.clear_current_scope()

        assert spawned, "the child never spawned"
        child = spawned[0]
        try:
            assert child.poll() is not None
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()


class TestCageRefusesToStartWhenCancelled:
    def test_cancelled_scope_prevents_the_container_from_starting(self, tmp_path: Path):
        executor = _make_executor({"runtime_mode": "cage"})
        test_case = datamodel.TestCaseSpec(id="test_001", type="runtime", raw={})
        profile = resolve_profile("offline_cli")

        scope = CancellationScope()
        scope.cancel("test-cancellation")
        cancellation.set_current_scope(scope)
        try:
            with (
                patch("nichebench.execution.orchestrator.subprocess.run") as mock_run,
                patch("nichebench.execution.orchestrator.subprocess.Popen") as mock_popen,
                pytest.raises(OperationCancelled),
            ):
                executor._run_container_runtime_task(
                    test_case=test_case,
                    workspace=SimpleNamespace(path=tmp_path),
                    agent_manifest={},
                    runtime_config=executor.evaluation_config,
                    profile=profile,
                    timeout_seconds=30,
                )
            mock_run.assert_not_called()
            mock_popen.assert_not_called()
        finally:
            cancellation.clear_current_scope()


class _FakeCageProcess:
    """``Popen`` stand-in that drives the cage's polling loop.

    ``on_poll`` runs once, on the first ``poll()`` call, and is where a test
    injects the interruption (or the cancellation) it wants to observe.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        self.pid = 4242
        self.stdout = io.BytesIO(b"")
        self.stderr = io.BytesIO(b"")
        self.returncode: Optional[int] = None
        self.signals: List[int] = []
        self.poll_calls = 0
        self.on_poll: Optional[Any] = None

    def poll(self) -> Optional[int]:
        self.poll_calls += 1
        if self.on_poll is not None:
            hook, self.on_poll = self.on_poll, None
            hook(self)
        return self.returncode

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)

    def terminate(self) -> None:
        self.signals.append(signal.SIGTERM)

    def kill(self) -> None:
        self.signals.append(signal.SIGKILL)

    def wait(self, timeout: Optional[float] = None) -> int:
        del timeout
        self.returncode = 0
        return 0


def _cage_executor(runtime_config: dict | None = None) -> orchestrator.TestExecutor:
    return _make_executor(
        {
            "runtime_mode": "cage",
            "runtime_container_image": "ghcr.io/opencode-ai/opencode:v0.14.0",
            **(runtime_config or {}),
        }
    )


def _cage_workspace(tmp_path: Path) -> Any:
    workspace = MagicMock()
    workspace.path = tmp_path
    workspace.run_artifacts_path = tmp_path / "results" / "run"
    return workspace


def _force_remove_calls(mock_run: Any) -> List[List[str]]:
    """Return every ``docker rm -f`` command the test's mock observed."""
    return [
        list(call.args[0])
        for call in mock_run.call_args_list
        if call.args and len(call.args[0]) >= 3 and list(call.args[0][:3]) == ["docker", "rm", "-f"]
    ]


class TestInterruptedCageIsRemoved:
    """An interrupt must never leave this task's cage container behind."""

    def test_keyboard_interrupt_on_the_historical_path_force_removes_the_cage(self, tmp_path: Path):
        executor = _cage_executor()
        test_case = datamodel.TestCaseSpec(id="test_001", type="runtime", raw={}, prompt="Implement task")
        workspace = _cage_workspace(tmp_path)
        profile = resolve_profile("offline_cli")

        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        try:
            with (
                patch("nichebench.execution.orchestrator.subprocess.run") as mock_run,
                patch("nichebench.execution.orchestrator.subprocess.Popen") as mock_popen,
            ):
                mock_run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
                child = MagicMock()
                # First call: the interrupt lands. Second call: the cleanup
                # path drains whatever the child produced.
                child.communicate.side_effect = [KeyboardInterrupt(), ("", "")]
                mock_popen.return_value = child

                with pytest.raises(KeyboardInterrupt):
                    executor._run_container_runtime_task(
                        test_case=test_case,
                        workspace=workspace,
                        agent_manifest={},
                        runtime_config=executor.evaluation_config,
                        profile=profile,
                        timeout_seconds=30,
                    )
        finally:
            cancellation.clear_current_scope()

        # The docker CLI child was stopped instead of being orphaned.
        assert child.kill.called
        # And this task's cage container was force-removed.
        removals = _force_remove_calls(mock_run)
        assert len(removals) == 1
        assert removals[0][3].startswith("nichebench-test-001-")

    def test_keyboard_interrupt_on_the_default_poll_path_force_removes_the_cage(self, tmp_path: Path):
        executor = _cage_executor({"runtime_watchdog_enable": True, "runtime_watchdog_poll_seconds": 0.01})
        test_case = datamodel.TestCaseSpec(id="test_002", type="runtime", raw={}, prompt="Implement task")
        workspace = _cage_workspace(tmp_path)
        profile = resolve_profile("offline_cli")

        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        try:
            with (
                patch("nichebench.execution.orchestrator.subprocess.run") as mock_run,
                patch("nichebench.execution.orchestrator.subprocess.Popen") as mock_popen,
            ):
                mock_run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
                child = _FakeCageProcess()
                child.on_poll = lambda proc: (_ for _ in ()).throw(KeyboardInterrupt())
                mock_popen.return_value = child

                with pytest.raises(KeyboardInterrupt):
                    executor._run_container_runtime_task(
                        test_case=test_case,
                        workspace=workspace,
                        agent_manifest={},
                        runtime_config=executor.evaluation_config,
                        profile=profile,
                        timeout_seconds=30,
                    )
        finally:
            cancellation.clear_current_scope()

        removals = _force_remove_calls(mock_run)
        assert len(removals) == 1
        assert removals[0][3].startswith("nichebench-test-002-")

    def test_cancellation_on_the_default_poll_path_stops_the_child_and_removes_the_cage(self, tmp_path: Path):
        executor = _cage_executor({"runtime_watchdog_enable": True, "runtime_watchdog_poll_seconds": 0.01})
        test_case = datamodel.TestCaseSpec(id="test_003", type="runtime", raw={}, prompt="Implement task")
        workspace = _cage_workspace(tmp_path)
        profile = resolve_profile("offline_cli")

        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        try:
            with (
                patch("nichebench.execution.orchestrator.subprocess.run") as mock_run,
                patch("nichebench.execution.orchestrator.subprocess.Popen") as mock_popen,
                pytest.raises(OperationCancelled),
            ):
                mock_run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
                child = _FakeCageProcess()
                # The run is cancelled while the cage is being polled.
                child.on_poll = lambda proc: scope.cancel("test-cancellation")
                mock_popen.return_value = child

                executor._run_container_runtime_task(
                    test_case=test_case,
                    workspace=workspace,
                    agent_manifest={},
                    runtime_config=executor.evaluation_config,
                    profile=profile,
                    timeout_seconds=30,
                )
        finally:
            cancellation.clear_current_scope()

        # The registered cancel callback stopped the docker CLI child...
        assert signal.SIGTERM in child.signals
        # ...and the cage container of this task was force-removed.
        removals = _force_remove_calls(mock_run)
        assert len(removals) == 1
        assert removals[0][3].startswith("nichebench-test-003-")


class TestRealSignalLeavesNoChildOrContainer:
    """A real signal must leave neither the docker CLI child nor the cage container behind."""

    def test_real_sigterm_on_the_historical_path_stops_the_child_and_removes_the_cage(self, tmp_path: Path):
        executor = _cage_executor()  # watchdog off → the historical ``_run_cage_command`` path
        test_case = datamodel.TestCaseSpec(id="test_020", type="runtime", raw={}, prompt="Implement task")
        workspace = _cage_workspace(tmp_path)
        profile = resolve_profile("offline_cli")

        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        spawned: List[subprocess.Popen] = []
        spawned_event = threading.Event()
        stop = threading.Event()
        real_popen = subprocess.Popen

        def _popen(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.Popen:
            # Swap the docker command for a harmless long-running child so the
            # test observes a real process without starting any container.
            if isinstance(cmd, list) and list(cmd[:2]) == ["docker", "run"]:
                cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
            proc = real_popen(cmd, *args, **kwargs)
            spawned.append(proc)
            spawned_event.set()
            return proc

        firer = threading.Thread(
            target=_fire_signal_after_spawn, args=(spawned_event, stop, signal.SIGTERM), daemon=True
        )
        try:
            scope.install_signal_handlers()
            firer.start()
            with (
                patch("nichebench.execution.orchestrator.subprocess.run") as mock_run,
                patch("nichebench.execution.orchestrator.subprocess.Popen", side_effect=_popen),
                pytest.raises(OperationCancelled, match="SIGTERM"),
            ):
                mock_run.return_value = MagicMock(returncode=0, stdout="ok", stderr="")
                executor._run_container_runtime_task(
                    test_case=test_case,
                    workspace=workspace,
                    agent_manifest={},
                    runtime_config=executor.evaluation_config,
                    profile=profile,
                    timeout_seconds=30,
                )
        finally:
            stop.set()
            firer.join(timeout=10)
            scope.restore_signal_handlers()
            cancellation.clear_current_scope()

        assert spawned, "the child never spawned"
        child = spawned[0]
        try:
            # The signal-raised cancellation stopped and reaped the child.
            assert child.poll() is not None
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()
        # And this task's cage container was force-removed.
        removals = _force_remove_calls(mock_run)
        assert len(removals) == 1
        assert removals[0][3].startswith("nichebench-test-020-")

    def test_signal_at_popen_return_on_the_poll_path_stops_the_child_and_removes_the_cage(self, tmp_path: Path):
        executor = _cage_executor({"runtime_watchdog_enable": True, "runtime_watchdog_poll_seconds": 0.01})
        test_case = datamodel.TestCaseSpec(id="test_021", type="runtime", raw={}, prompt="Implement task")
        workspace = _cage_workspace(tmp_path)
        profile = resolve_profile("offline_cli")

        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        spawned: List[Any] = []

        def _popen_signalling_return(*args: Any, **kwargs: Any) -> _FakeCageProcess:
            child = _FakeCageProcess(*args, **kwargs)
            spawned.append(child)
            # The signal lands inside ``Popen``, before the handle is bound to
            # ``proc``; without deferral the cleanup would never see this child.
            os.kill(os.getpid(), signal.SIGTERM)
            return child

        try:
            scope.install_signal_handlers()
            with (
                patch("nichebench.execution.orchestrator.subprocess.run") as mock_run,
                patch("nichebench.execution.orchestrator.subprocess.Popen", side_effect=_popen_signalling_return),
                pytest.raises(OperationCancelled, match="SIGTERM"),
            ):
                mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
                executor._run_container_runtime_task(
                    test_case=test_case,
                    workspace=workspace,
                    agent_manifest={},
                    runtime_config=executor.evaluation_config,
                    profile=profile,
                    timeout_seconds=30,
                )
        finally:
            scope.restore_signal_handlers()
            cancellation.clear_current_scope()

        assert spawned, "the child never spawned"
        # The bound handle was signalled instead of being dropped on the floor...
        assert signal.SIGTERM in spawned[0].signals
        # ...and this task's cage container was force-removed.
        removals = _force_remove_calls(mock_run)
        assert len(removals) == 1
        assert removals[0][3].startswith("nichebench-test-021-")


def _interrupting_cage_child() -> MagicMock:
    """A ``Popen`` stand-in whose first ``communicate`` is interrupted."""
    child = MagicMock()
    child.communicate.side_effect = [KeyboardInterrupt(), ("", "")]
    return child


class TestSequentialTeardownSurvivesSecondSignal:
    """A second SIGINT/SIGTERM must not abort teardown before the removal."""

    def test_second_interrupt_inside_the_removal_retries_the_removal(self, tmp_path: Path):
        executor = _cage_executor()
        test_case = datamodel.TestCaseSpec(id="test_010", type="runtime", raw={}, prompt="Implement task")
        workspace = _cage_workspace(tmp_path)
        profile = resolve_profile("offline_cli")

        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        rm_commands: List[List[str]] = []

        def _fake_run(cmd: List[str], *args: Any, **kwargs: Any) -> MagicMock:
            del args, kwargs
            if list(cmd[:3]) == ["docker", "rm", "-f"]:
                rm_commands.append(list(cmd))
                if len(rm_commands) == 1:
                    # Deterministic stand-in for a second signal landing inside
                    # ``docker rm -f``: this attempt dies before removing anything.
                    raise KeyboardInterrupt("second interrupt")
            return MagicMock(returncode=0, stdout="", stderr="")

        try:
            with (
                patch("nichebench.execution.orchestrator.subprocess.run", side_effect=_fake_run),
                patch("nichebench.execution.orchestrator.subprocess.Popen") as mock_popen,
                pytest.raises(KeyboardInterrupt, match="second interrupt"),
            ):
                mock_popen.return_value = _interrupting_cage_child()
                executor._run_container_runtime_task(
                    test_case=test_case,
                    workspace=workspace,
                    agent_manifest={},
                    runtime_config=executor.evaluation_config,
                    profile=profile,
                    timeout_seconds=30,
                )
        finally:
            cancellation.clear_current_scope()

        # The interrupted attempt was retried, and both attempts targeted this
        # task's cage container.
        assert len(rm_commands) == 2
        assert all(cmd[:3] == ["docker", "rm", "-f"] for cmd in rm_commands)
        assert all(cmd[3].startswith("nichebench-test-010-") for cmd in rm_commands)

    @pytest.mark.parametrize("second_signum", [signal.SIGINT, signal.SIGTERM])
    def test_real_second_signal_during_the_removal_completes_it(self, tmp_path: Path, second_signum: int):
        """Deliver real signals: the second one lands inside ``docker rm -f``."""
        executor = _cage_executor()
        test_case = datamodel.TestCaseSpec(id="test_011", type="runtime", raw={}, prompt="Implement task")
        workspace = _cage_workspace(tmp_path)
        profile = resolve_profile("offline_cli")

        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        communicate_entered = threading.Event()
        rm_entered = threading.Event()
        rm_completed = threading.Event()
        stop = threading.Event()
        communicate_calls = {"count": 0}
        rm_commands: List[List[str]] = []

        def _communicate(timeout: Optional[float] = None) -> tuple[str, str]:
            del timeout
            communicate_calls["count"] += 1
            if communicate_calls["count"] == 1:
                communicate_entered.set()
                # Park until the first real SIGINT unwinds this wait.
                threading.Event().wait(timeout=10)
            return "", ""

        def _fake_run(cmd: List[str], *args: Any, **kwargs: Any) -> MagicMock:
            del args, kwargs
            if list(cmd[:3]) == ["docker", "rm", "-f"]:
                rm_commands.append(list(cmd))
                rm_entered.set()
                # Long enough for the second real signal to land inside this
                # attempt; without the signal region it would abort here.
                time.sleep(0.5)
                rm_completed.set()
            return MagicMock(returncode=0, stdout="", stderr="")

        def _fire_signal_after(event: threading.Event, signum: int) -> None:
            if not event.wait(timeout=10):
                return
            time.sleep(0.05)
            if not stop.is_set():
                os.kill(os.getpid(), signum)

        first_signal = threading.Thread(
            target=_fire_signal_after, args=(communicate_entered, signal.SIGINT), daemon=True
        )
        second_signal = threading.Thread(target=_fire_signal_after, args=(rm_entered, second_signum), daemon=True)
        previous_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            scope.install_signal_handlers()
            first_signal.start()
            second_signal.start()
            with (
                patch("nichebench.execution.orchestrator.subprocess.run", side_effect=_fake_run),
                patch("nichebench.execution.orchestrator.subprocess.Popen") as mock_popen,
                pytest.raises(KeyboardInterrupt, match="Run cancelled by SIGINT"),
            ):
                child = MagicMock()
                child.communicate.side_effect = _communicate
                mock_popen.return_value = child
                executor._run_container_runtime_task(
                    test_case=test_case,
                    workspace=workspace,
                    agent_manifest={},
                    runtime_config=executor.evaluation_config,
                    profile=profile,
                    timeout_seconds=30,
                )
        finally:
            stop.set()
            first_signal.join(timeout=10)
            second_signal.join(timeout=10)
            scope.restore_signal_handlers()
            cancellation.clear_current_scope()

        # The removal attempt interrupted by the second signal still ran to
        # completion, exactly once, and the first interruption is what
        # propagated (exit code 130 would follow).
        assert rm_entered.is_set()
        assert rm_completed.is_set()
        assert len(rm_commands) == 1
        assert rm_commands[0][3].startswith("nichebench-test-011-")
        # The handlers the run installed were restored for the rest of pytest.
        assert signal.getsignal(signal.SIGINT) is previous_handlers[signal.SIGINT]
        assert signal.getsignal(signal.SIGTERM) is previous_handlers[signal.SIGTERM]

    def test_clean_interrupted_removal_makes_exactly_one_attempt(self, tmp_path: Path):
        """Without a second signal the removal runs once — no spurious retry."""
        # DDEV probing off so ``docker rm -f`` is the only subprocess.run of
        # the whole attempt and the count below is exact.
        executor = _cage_executor({"runtime_container_enable_ddev": False})
        test_case = datamodel.TestCaseSpec(id="test_013", type="runtime", raw={}, prompt="Implement task")
        workspace = _cage_workspace(tmp_path)
        profile = resolve_profile("offline_cli")

        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        run_commands: List[List[str]] = []

        def _fake_run(cmd: List[str], *args: Any, **kwargs: Any) -> MagicMock:
            del args, kwargs
            run_commands.append(list(cmd))
            return MagicMock(returncode=0, stdout="", stderr="")

        try:
            with (
                patch("nichebench.execution.orchestrator.subprocess.run", side_effect=_fake_run),
                patch("nichebench.execution.orchestrator.subprocess.Popen") as mock_popen,
                pytest.raises(KeyboardInterrupt),
            ):
                mock_popen.return_value = _interrupting_cage_child()
                executor._run_container_runtime_task(
                    test_case=test_case,
                    workspace=workspace,
                    agent_manifest={},
                    runtime_config=executor.evaluation_config,
                    profile=profile,
                    timeout_seconds=30,
                )
        finally:
            cancellation.clear_current_scope()

        # The single ``docker rm -f`` is the only subprocess.run of the
        # teardown: a clean removal is never retried.
        assert len(run_commands) == 1
        assert run_commands[0][:3] == ["docker", "rm", "-f"]
        assert run_commands[0][3].startswith("nichebench-test-013-")

    def test_failure_between_spawn_and_poll_stops_the_child_and_removes_the_cage(self, tmp_path: Path):
        executor = _cage_executor({"runtime_watchdog_enable": True, "runtime_watchdog_poll_seconds": 0.01})
        test_case = datamodel.TestCaseSpec(id="test_012", type="runtime", raw={}, prompt="Implement task")
        workspace = _cage_workspace(tmp_path)
        profile = resolve_profile("offline_cli")

        scope = CancellationScope()
        # Fail inside the pre-poll window: after the child spawned and the
        # readers started, before the polling loop took ownership of teardown.
        scope.register = MagicMock(side_effect=RuntimeError("register failed"))  # type: ignore[method-assign]
        cancellation.set_current_scope(scope)
        try:
            with (
                patch("nichebench.execution.orchestrator.subprocess.run") as mock_run,
                patch("nichebench.execution.orchestrator.subprocess.Popen") as mock_popen,
                pytest.raises(RuntimeError, match="register failed"),
            ):
                mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
                child = _FakeCageProcess()
                mock_popen.return_value = child
                executor._run_container_runtime_task(
                    test_case=test_case,
                    workspace=workspace,
                    agent_manifest={},
                    runtime_config=executor.evaluation_config,
                    profile=profile,
                    timeout_seconds=30,
                )
        finally:
            cancellation.clear_current_scope()

        # The child was stopped and this task's cage container removed even
        # though the polling loop never ran.
        assert signal.SIGTERM in child.signals
        removals = _force_remove_calls(mock_run)
        assert len(removals) == 1
        assert removals[0][3].startswith("nichebench-test-012-")


class TestRunCageCommandPrePollCleanup:
    def test_interrupt_between_spawn_and_first_poll_stops_the_child(self):
        """A signal right after ``Popen`` (before the first poll) must not orphan the child."""
        scope = CancellationScope()
        spawned: List[subprocess.Popen] = []
        real_popen = subprocess.Popen

        def _capturing_popen(*args: Any, **kwargs: Any) -> subprocess.Popen:
            proc = real_popen(*args, **kwargs)
            spawned.append(proc)
            return proc

        class _InterruptFirstMonotonic:
            """``time`` proxy whose first ``monotonic`` call raises.

            In ``_run_cage_command`` that call sits between the spawn and the
            first poll — exactly the narrow pre-poll window under test.
            """

            def __init__(self) -> None:
                self._real = time
                self._calls = 0

            def monotonic(self) -> float:
                self._calls += 1
                if self._calls == 1:
                    raise KeyboardInterrupt("pre-poll interrupt")
                return self._real.monotonic()

            def __getattr__(self, name: str) -> Any:
                return getattr(self._real, name)

        with (
            patch("nichebench.execution.runtime.cage.mixin.subprocess.Popen", side_effect=_capturing_popen),
            patch("nichebench.execution.runtime.cage.mixin.time", _InterruptFirstMonotonic()),
            pytest.raises(KeyboardInterrupt, match="pre-poll interrupt"),
        ):
            _run_cage_command(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                timeout_seconds=30,
                token=scope.token,
            )

        assert spawned, "the child never spawned"
        child = spawned[0]
        try:
            # The pre-poll interrupt stopped and reaped the child instead of
            # leaving it running until the hard timeout.
            assert child.poll() is not None
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()
