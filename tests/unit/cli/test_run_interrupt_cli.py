"""CLI behaviour when a run is interrupted.

Covers the interrupt-safety contract of the ``run`` command:

* ``SIGINT``/``SIGTERM`` during a run must exit with the conventional code
  for the signal (130 / 143) instead of reporting a completed run,
* the partial results must still be reported and the results directory must
  still be announced,
* the run must not swallow the interruption as a normal completion.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from nichebench.cli.app import app
from nichebench.execution.cancellation import OperationCancelled

runner = CliRunner()


def _fake_framework() -> dict:
    """A single framework with one quiz task."""
    task = MagicMock()
    task.task_type = "quiz"
    testcase = MagicMock()
    testcase.id = "quiz_001"
    task.testcases = [testcase]
    return {"drupal": [task]}


def _fake_config(results_dir: Path) -> MagicMock:
    config = MagicMock()
    config.get_mut_config.return_value = {"provider": "groq", "model": "m", "parameters": {}}
    config.get_judge_config.return_value = {"provider": "openai", "model": "j", "parameters": {}}
    config.get_evaluation_config.return_value = {"parallelism": 1, "trials": 1}
    config.get_network_config.return_value = {"timeout": 30, "retry_attempts": 1, "retry_delay": 1}
    config.get_results_config.return_value = {"base_dir": str(results_dir)}
    return config


def _invoke_cancelled_run(tmp_path: Path, monkeypatch, exc: BaseException):
    """Run the CLI with an executor whose run is interrupted."""
    results_dir = tmp_path / "results"
    results_dir.mkdir(parents=True, exist_ok=True)

    executor = MagicMock()
    executor.setup_results_directory.return_value = (
        results_dir / "details.jsonl",
        results_dir / "summary.json",
        results_dir,
    )
    executor.execute_tests_parallel.side_effect = exc

    monkeypatch.setattr("nichebench.cli.commands.run.discover_frameworks", lambda root: _fake_framework())
    monkeypatch.setattr("nichebench.cli.commands.run.get_config", lambda: _fake_config(results_dir))
    monkeypatch.setattr("nichebench.cli.commands.run.TestExecutor", lambda *args, **kwargs: executor)
    monkeypatch.setenv("COLUMNS", "200")

    return runner.invoke(app, ["run", "drupal", "quiz"])


class TestInterruptedRun:
    def test_sigterm_exits_with_143(self, tmp_path: Path, monkeypatch):
        result = _invoke_cancelled_run(tmp_path, monkeypatch, OperationCancelled("SIGTERM"))
        assert result.exit_code == 143

    def test_sigint_exits_with_130(self, tmp_path: Path, monkeypatch):
        result = _invoke_cancelled_run(tmp_path, monkeypatch, KeyboardInterrupt())
        assert result.exit_code == 130

    @pytest.mark.parametrize("exc", [OperationCancelled("SIGTERM"), KeyboardInterrupt()])
    def test_cancelled_run_is_reported(self, tmp_path: Path, monkeypatch, exc):
        result = _invoke_cancelled_run(tmp_path, monkeypatch, exc)
        assert "Run cancelled" in result.output

    @pytest.mark.parametrize("exc", [OperationCancelled("SIGTERM"), KeyboardInterrupt()])
    def test_cancelled_run_still_reports_the_results_directory(self, tmp_path: Path, monkeypatch, exc):
        result = _invoke_cancelled_run(tmp_path, monkeypatch, exc)
        assert "Results saved to" in result.output
