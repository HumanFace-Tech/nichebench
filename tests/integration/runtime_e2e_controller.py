"""Subprocess controller for the public runtime E2E integration test.

The controller runs **one** runtime task through the production
``TestExecutor`` lifecycle inside its own process:

    workspace clone -> DDEV start -> cage container -> deterministic checks
    -> judge -> persistence -> teardown

Running out-of-process is what makes a *real* ``SIGINT`` possible: the parent
test can interrupt the controller while the cage container is still running,
and the production cancellation / teardown path has to cope with it.

Nothing here reimplements harness behaviour.  The executor, the category
dispatcher, the parallel cancellation handling, the persistence helpers and
the runtime scorer are the production ones.  Only the two external model
boundaries are scripted:

* the **judge** — both model-client entry points are replaced by a fixed,
  valid verdict, so the real judge adapter parses it and recomputes the
  rubric score (no credentials, no network);
* the **agent** — the cage image ships a shell shim instead of OpenCode.

The host's provider credentials are cut off at the cage boundary, so no API
key can reach the container.

Usage::

    python runtime_e2e_controller.py --manifest <path> --workdir <dir> \\
        --image <ref> [--judge-response <path>] [--interrupt] [--parallelism N]

Exit codes: ``0`` on a completed run, ``130``/``143`` when the run was
interrupted by ``SIGINT``/``SIGTERM``, ``1`` on an unexpected failure.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Dict, Optional

FRAMEWORK = "drupal_runtime"
CATEGORY = "runtime"

#: File the fixture shim writes into the output island once the cage is up
#: and the agent is "ready".  The watcher waits for it before interrupting.
READY_MARKER_NAME = "e2e_ready_marker"

#: Hard timeout for the cage command.  The interrupted task must be stopped
#: long before this; it only bounds a run where the interruption never lands.
RUNTIME_TIMEOUT_MINUTES = 20


class UnexpectedModelCall(BaseException):
    """Raised when the harness calls a model where none is allowed.

    Derives from ``BaseException`` so the ordinary ``except Exception``
    handlers of the scoring path cannot turn it into a scored failure row.
    """


class _StubConfig:
    """Minimal ``get_config()`` surface used by ``TestExecutor``.

    The controller must not depend on a ``nichebench.yml`` in the working
    directory: every runtime knob is passed explicitly instead.
    """

    def __init__(self, evaluation: Dict[str, Any]) -> None:
        self._evaluation = evaluation

    def get_evaluation_config(self, profile: Optional[str] = None) -> Dict[str, Any]:
        """Return the effective evaluation block (same object every call)."""
        del profile
        return self._evaluation

    def get_model_string(self, model_config: Dict[str, Any]) -> str:
        """Return the ``provider/model`` string for a model config block."""
        return f"{model_config['provider']}/{model_config['model']}"


def _runtime_config(image: str, parallelism: int) -> Dict[str, Any]:
    """Build the evaluation block for one E2E run.

    Only existing configuration switches are used.  The in-cage DDEV
    requirement, the capture lane and the watchdog are switched off because
    the fixture image ships a plain shell shim (no OpenCode session database);
    the host-side DDEV setup and the scoring commands stay real.
    """
    return {
        "save_full_prompts": True,
        "save_raw_outputs": True,
        "parallelism": parallelism,
        "trials": 1,
        "runtime_mode": "cage",
        "runtime_container_image": image,
        "runtime_container_user": "1000:1000",
        "runtime_container_read_only": False,
        "runtime_container_enable_ddev": False,
        "runtime_timeout_minutes": RUNTIME_TIMEOUT_MINUTES,
        "runtime_max_workers": parallelism,
        "runtime_max_concurrent_projects": 1,
        "runtime_slot_timeout_seconds": 3600,
        "runtime_keep_workspaces": False,
        "runtime_watchdog_enable": False,
        "runtime_capture_enable": False,
        "runtime_enable_review_nudge": False,
        "runtime_enable_diagnostics": True,
        "runtime_tool_allowlist_enforce": False,
        "runtime_judge_samples": 1,
        "runtime_smoke_preflight_enabled": False,
        "runtime_hints_enabled": False,
        "runtime_artifact_retention": "standard",
    }


def _install_model_stub(response_text: Optional[str]) -> None:
    """Replace both model-client entry points with a scripted answer.

    ``generate`` and ``generate_with_messages`` are both replaced, so no call
    can fall through to the real client.  Without a scripted answer the stub
    fails immediately: the interrupted run must never reach the judge.
    """
    from nichebench.providers.litellm_client import LiteLLMClient

    def _stub(self: Any, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        del self, args
        if response_text is None:
            raise UnexpectedModelCall("the harness called a model where none is allowed")
        return {"model": str(kwargs.get("model", "stub")), "output": response_text}

    LiteLLMClient.generate = _stub  # type: ignore[method-assign]
    LiteLLMClient.generate_with_messages = _stub  # type: ignore[method-assign]


def _strip_provider_credentials() -> None:
    """Keep the host's provider credentials out of the cage."""
    from nichebench.execution import orchestrator

    orchestrator.TestExecutor._get_provider_api_keys = staticmethod(lambda _provider: {})  # type: ignore[assignment]


def _interrupt_when_ready(workdir: Path, timeout: float, state: Dict[str, Any]) -> None:
    """Interrupt the run once the cage signalled readiness.

    The signal goes to this process only — never to the process group — so
    the Docker child is not signalled behind the harness' back.  When the
    marker never appears the run is still stopped, but the reason is
    reported as a readiness timeout instead of an interruption.
    """
    deadline = time.monotonic() + timeout
    pattern = f"workspaces/*/results/run/{READY_MARKER_NAME}"
    while time.monotonic() < deadline:
        if any(workdir.glob(pattern)):
            state["ready"] = True
            os.kill(os.getpid(), signal.SIGINT)
            return
        time.sleep(0.2)
    state["ready"] = False
    state["timeout"] = True
    os.kill(os.getpid(), signal.SIGINT)


def _parse_args(argv: Optional[list[str]]) -> argparse.Namespace:
    """Parse the controller command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, help="runtime manifest inside the prepared source repo")
    parser.add_argument("--workdir", required=True, help="working directory for workspaces/ and results/")
    parser.add_argument("--image", required=True, help="cage container image reference")
    parser.add_argument("--judge-response", default=None, help="fixed judge verdict returned by the model client")
    parser.add_argument("--interrupt", action="store_true", help="SIGINT this process once the cage is ready")
    parser.add_argument("--interrupt-timeout", type=float, default=900.0, help="seconds to wait for the ready marker")
    parser.add_argument("--parallelism", type=int, default=1, help="executor parallelism (1 = sequential)")
    return parser.parse_args(argv)


def _run(args: argparse.Namespace) -> int:
    """Run one runtime task and return the process exit code."""
    from nichebench.core.framework_loader import load_testcase_from_file
    from nichebench.execution.cancellation import OperationCancelled, exit_code_for_cancellation

    workdir = Path(args.workdir).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    os.chdir(workdir)

    response_text = None
    if args.judge_response:
        response_text = Path(args.judge_response).read_text(encoding="utf-8")
    _install_model_stub(response_text)
    _strip_provider_credentials()

    runtime_config = _runtime_config(args.image, args.parallelism)
    mut_config = {"provider": "openai", "model": "gpt-5", "parameters": {}}
    judge_config = {"provider": "openai", "model": "gpt-5", "parameters": {}}
    network_config = {"timeout": 120, "retry_attempts": 1, "retry_delay": 1}
    results_config = {"timestamp_format": "%Y%m%d_%H%M%S", "auto_report": False, "save_format": "jsonl"}

    from nichebench.execution import orchestrator

    def _stub_config(*_args: Any, **_kwargs: Any) -> _StubConfig:
        return _StubConfig(runtime_config)

    orchestrator.get_config = _stub_config  # type: ignore[assignment]
    executor = orchestrator.TestExecutor(
        FRAMEWORK,
        CATEGORY,
        mut_config,
        judge_config,
        network_config,
        args.parallelism,
    )
    executor.evaluation_config.update(runtime_config)

    details_path, summary_path, _outdir = executor.setup_results_directory(results_config)
    test_case = load_testcase_from_file(Path(args.manifest).resolve())

    interrupt_state: Dict[str, Any] = {}
    if args.interrupt:
        threading.Thread(
            target=_interrupt_when_ready,
            args=(workdir, args.interrupt_timeout, interrupt_state),
            daemon=True,
        ).start()

    def _save(result: Any) -> None:
        executor.save_incremental_result(result, details_path)

    def _summarize(results: list[Any]) -> None:
        executor.update_summary(results, summary_path, None, runtime_config)

    try:
        executor.execute_tests_parallel([test_case], None, _save, _summarize, trials=1)
    except (KeyboardInterrupt, OperationCancelled) as exc:
        if interrupt_state.get("timeout"):
            print(
                "the cage never signalled readiness: the ready marker did not appear",
                file=sys.stderr,
            )
            return 1
        print(f"run interrupted: {type(exc).__name__}", file=sys.stderr)
        return exit_code_for_cancellation(exc)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point: run one task and return the process exit code."""
    args = _parse_args(argv)
    try:
        return _run(args)
    except BaseException:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
