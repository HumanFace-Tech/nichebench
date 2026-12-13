"""Executor-flow behaviour when a runtime task is cancelled.

A cancelled runtime task must:

* not launch a cage container,
* still run the workspace teardown (the DDEV project of *this* task is
  removed; projects that existed before the run are never touched),
* propagate the cancellation instead of turning it into a scored failure.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pytest

from nichebench.core import datamodel
from nichebench.execution import cancellation, orchestrator
from nichebench.execution.cancellation import CancellationScope, OperationCancelled
from nichebench.execution.runtime import concurrency


def _make_executor(runtime_config: Dict[str, Any]) -> orchestrator.TestExecutor:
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


def _runtime_case(test_id: str = "runtime_cancel") -> datamodel.TestCaseSpec:
    return datamodel.TestCaseSpec(
        id=test_id,
        type="runtime",
        raw={"checks": [], "llm_judge": {"checklist": []}},
        prompt="Do the runtime task",
    )


def _run_flow(executor: orchestrator.TestExecutor, case: datamodel.TestCaseSpec, container: Any) -> Any:
    """Run the runtime flow with the cage and the scorer stubbed out."""
    with (
        patch.object(executor, "_run_runtime_preflight_host", return_value=[]),
        patch.object(executor, "_run_runtime_preflight_workspace", return_value=[]),
        patch.object(executor, "_inject_task_markdown"),
        patch.object(executor, "_load_runtime_checks", return_value=[]),
        patch.object(executor, "_run_container_runtime_task_with_retry", side_effect=container),
    ):
        return executor.execute_runtime_test(case)  # type: ignore[attr-defined]


class TestCancelledRuntimeTask:
    def test_cancelled_scope_never_launches_the_cage(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv(concurrency.SLOT_DIR_ENV_VAR, str(tmp_path / "slots"))
        executor = _make_executor({"runtime_mode": "cage"})

        scope = CancellationScope()
        scope.cancel("test-cancellation")
        cancellation.set_current_scope(scope)
        try:
            with (
                patch.object(executor, "_run_container_runtime_task_with_retry") as mock_container,
                pytest.raises(OperationCancelled),
            ):
                _run_flow(executor, _runtime_case(), container=MagicMock())
            mock_container.assert_not_called()
        finally:
            cancellation.clear_current_scope()

    def test_cancellation_during_the_agent_run_still_cleans_the_workspace(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv(concurrency.SLOT_DIR_ENV_VAR, str(tmp_path / "slots"))
        executor = _make_executor({"runtime_mode": "cage"})

        def container(**_kwargs: Any):
            raise OperationCancelled("cancelled")

        cleanup_calls: list[dict] = []
        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        try:
            with (
                patch("nichebench.execution.orchestrator.RuntimeScorer"),
                patch(
                    "nichebench.execution.runtime.executor.cleanup.cleanup_workspace",
                    side_effect=lambda **kwargs: cleanup_calls.append(kwargs),
                ),
                pytest.raises(OperationCancelled),
            ):
                _run_flow(executor, _runtime_case(), container=container)
        finally:
            cancellation.clear_current_scope()

        # The teardown ran even though the task was cancelled.
        assert len(cleanup_calls) == 1
        # Only this task's workspace is torn down.
        assert cleanup_calls[0]["use_runtime_workspace"] is False

    def test_cancellation_is_not_reported_as_a_scored_failure(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv(concurrency.SLOT_DIR_ENV_VAR, str(tmp_path / "slots"))
        executor = _make_executor({"runtime_mode": "cage"})

        def container(**_kwargs: Any):
            raise OperationCancelled("cancelled")

        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        try:
            with (
                patch("nichebench.execution.orchestrator.RuntimeScorer"),
                pytest.raises(OperationCancelled),
            ):
                _run_flow(executor, _runtime_case(), container=container)
        finally:
            cancellation.clear_current_scope()


class TestCancellationCheckpoints:
    def test_cancellation_after_the_slot_is_taken_stops_before_workspace_setup(self, tmp_path: Path, monkeypatch):
        """The run is cancelled between the host-slot wait and the first stage."""
        monkeypatch.setenv(concurrency.SLOT_DIR_ENV_VAR, str(tmp_path / "slots"))
        executor = _make_executor({"runtime_mode": "cage"})

        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        finalized: list[Any] = []

        @contextlib.contextmanager
        def cancel_while_waiting(max_slots: int, timeout_seconds: float = 3600, root: Any = None):
            del timeout_seconds, root
            scope.cancel("test-cancellation")
            yield max_slots

        try:
            with (
                patch("nichebench.execution.runtime.concurrency.runtime_host_slots", cancel_while_waiting),
                patch("nichebench.execution.runtime.executor.stages.stage_workspace_setup") as mock_setup,
                patch(
                    "nichebench.execution.runtime.executor.cleanup.finalize_capture",
                    side_effect=lambda **kwargs: finalized.append(kwargs),
                ),
                pytest.raises(OperationCancelled),
            ):
                executor.execute_runtime_test(_runtime_case())  # type: ignore[attr-defined]
        finally:
            cancellation.clear_current_scope()

        # No workspace was created for a run that was already cancelled.
        mock_setup.assert_not_called()
        # The teardown still ran, exactly once.
        assert len(finalized) == 1

    def test_finalisation_runs_once_when_a_stage_is_cancelled(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv(concurrency.SLOT_DIR_ENV_VAR, str(tmp_path / "slots"))
        executor = _make_executor({"runtime_mode": "cage"})

        def container(**_kwargs: Any):
            raise OperationCancelled("cancelled")

        finalized: list[Any] = []
        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        try:
            with (
                patch("nichebench.execution.orchestrator.RuntimeScorer"),
                patch(
                    "nichebench.execution.runtime.executor.cleanup.finalize_capture",
                    side_effect=lambda **kwargs: finalized.append(kwargs),
                ),
                pytest.raises(OperationCancelled),
            ):
                _run_flow(executor, _runtime_case(), container=container)
        finally:
            cancellation.clear_current_scope()

        # The stage body's ``finally`` and the outer interruption handler
        # both reach the teardown; it must run exactly once.
        assert len(finalized) == 1


class TestCancellationIsNeverScored:
    """A cancelled run must not leak an outcome into the scored rows."""

    def test_ordinary_exception_after_cancellation_is_not_converted_to_a_row(self, tmp_path: Path, monkeypatch):
        """A teardown error caused by the interruption is not a scored failure."""
        monkeypatch.setenv(concurrency.SLOT_DIR_ENV_VAR, str(tmp_path / "slots"))
        executor = _make_executor({"runtime_mode": "cage"})

        def container(**_kwargs: Any):
            # The interruption killed the cage; its teardown then fails with
            # an ordinary exception.
            scope.cancel("test-cancellation")
            raise RuntimeError("teardown exploded")

        scope = CancellationScope()
        cancellation.set_current_scope(scope)
        try:
            with (
                patch("nichebench.execution.orchestrator.RuntimeScorer"),
                patch("nichebench.execution.runtime.executor.stages.handle_exception") as mock_handle,
                pytest.raises(OperationCancelled),
            ):
                _run_flow(executor, _runtime_case(), container=container)
        finally:
            cancellation.clear_current_scope()

        # The exception never reached the scored-row conversion.
        mock_handle.assert_not_called()

    def test_cancellation_before_the_final_return_is_not_returned_as_a_result(self, tmp_path: Path, monkeypatch):
        """A cancellation after the last stage checkpoint still propagates."""
        monkeypatch.setenv(concurrency.SLOT_DIR_ENV_VAR, str(tmp_path / "slots"))
        executor = _make_executor({"runtime_mode": "cage", "runtime_enable_review_nudge": False})

        def container(**_kwargs: Any):
            return ("out", "in", "log", {}, "image", None, None)

        scope = CancellationScope()
        cancellation.set_current_scope(scope)

        def cancel_during_finalization(**_kwargs: Any) -> None:
            scope.cancel("test-cancellation")

        try:
            with (
                patch("nichebench.execution.orchestrator.RuntimeScorer"),
                patch(
                    "nichebench.execution.runtime.executor.stages.stage_artifact_finalization",
                    side_effect=cancel_during_finalization,
                ),
                pytest.raises(OperationCancelled),
            ):
                _run_flow(executor, _runtime_case(), container=container)
        finally:
            cancellation.clear_current_scope()
