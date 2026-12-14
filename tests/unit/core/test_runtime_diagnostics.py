"""Hardening gate tests for runtime diagnostics system.

Covers tasks:
  5.1 — Stage contract completeness
  5.2 — Failure taxonomy determinism fixtures
  5.3 — Compatibility drift signals
  5.4 — Cleanup invariants
"""

from pathlib import Path

import pytest

from nichebench.execution.diagnostics.trace import (
    RUNTIME_STAGES,
    RuntimeTrace,
    classify_runtime_failure,
    first_failed_stage,
)

# ---------------------------------------------------------------------------
# Task 5.1 — Stage contract completeness
# ---------------------------------------------------------------------------


def test_all_stages_are_recorded_in_order():
    """Every stage in RUNTIME_STAGES must appear in the final trace."""
    trace = RuntimeTrace(test_id="dt")
    for stage in RUNTIME_STAGES:
        trace.stage_start(stage)
        trace.stage_end(stage, "passed")
    payload = trace.finalize()

    recorded_stages = [s["stage"] for s in payload["stages"]]
    assert recorded_stages == list(RUNTIME_STAGES)


def test_stage_cannot_end_before_it_starts():
    """stage_end must be called only after stage_start."""
    trace = RuntimeTrace(test_id="dt")

    with pytest.raises(ValueError, match="not currently open"):
        trace.stage_end("agent_execution", "failed")


def test_stage_cannot_start_before_previous_ends():
    """Overlapping/nested stages are not allowed."""
    trace = RuntimeTrace(test_id="dt")
    trace.stage_start("config_resolution")
    trace.stage_end("config_resolution", "passed")
    trace.stage_start("workspace_setup")
    trace.stage_end("workspace_setup", "passed")

    # Opening an already-active stage raises
    trace.stage_start("agent_execution")
    with pytest.raises(ValueError, match="already open"):
        trace.stage_start("agent_execution")


def test_finalize_rejects_unclosed_stage():
    """finalize() must raise if a stage is still in_progress."""
    trace = RuntimeTrace(test_id="dt")
    trace.stage_start("config_resolution")
    trace.stage_end("config_resolution", "passed")
    trace.stage_start("workspace_setup")
    # Intentionally skip close

    with pytest.raises(ValueError, match="unclosed"):
        trace.finalize()


def test_finalize_succeeds_when_all_stages_closed():
    """finalize() succeeds only when every stage is closed."""
    trace = RuntimeTrace(test_id="dt")
    for stage in RUNTIME_STAGES:
        trace.stage_start(stage)
        trace.stage_end(stage, "passed")
    # Must not raise
    payload = trace.finalize()
    assert "stages" in payload
    assert len(payload["stages"]) == len(RUNTIME_STAGES)


def test_finalize_without_artifact_dir():
    """finalize() must work without an artifact_dir (no disk I/O)."""
    trace = RuntimeTrace(test_id="dt")
    trace.stage_start("config_resolution")
    trace.stage_end("config_resolution", "passed")
    payload = trace.finalize()
    assert "stages" in payload


# ---------------------------------------------------------------------------
# Task 5.2 — Failure taxonomy determinism fixtures
# ---------------------------------------------------------------------------

FAILURE_CLASSES = [
    "deterministic_checks",
    "drupal_environment",
    "network_connectivity",
    "model_protocol_compatibility",
    "runtime_execution",
    "unknown",
]


@pytest.mark.parametrize("failure_class", FAILURE_CLASSES)
def test_classification_is_deterministic_across_calls(failure_class):
    """Identical inputs must always produce bit-identical RuntimeFailure."""
    seeds = {
        "deterministic_checks": dict(
            error="expected file to exist",
            failed_critical_check=True,
            failed_stage="deterministic_checks",
        ),
        "drupal_environment": dict(
            error="ddev start failed: network unreachable",
            failed_critical_check=False,
            failed_stage="environment_bootstrap",
        ),
        "network_connectivity": dict(
            error="ConnectionError: cannot reach proxy",
            failed_critical_check=False,
            failed_stage="agent_execution",
        ),
        "model_protocol_compatibility": dict(
            error="malformed response: missing output_index",
            failed_critical_check=False,
            failed_stage="agent_execution",
        ),
        "runtime_execution": dict(
            error="RuntimeError: process exited with code 127",
            failed_critical_check=False,
            failed_stage="agent_execution",
        ),
        "unknown": dict(
            error="Something unexpected happened",
            failed_critical_check=False,
            failed_stage="unknown",
        ),
    }

    kwargs = seeds[failure_class]
    results = [classify_runtime_failure(**kwargs) for _ in range(10)]

    # All results must be identical
    for r in results[1:]:
        assert r.failure_class == results[0].failure_class
        assert r.failure_code == results[0].failure_code
        assert r.signature == results[0].signature


def _failure_seed(failure_class):
    if failure_class == "deterministic_checks":
        return dict(error="check failed", failed_critical_check=True, failed_stage="deterministic_checks")
    if failure_class == "drupal_environment":
        return dict(error="ddev start failed", failed_critical_check=False, failed_stage="environment_bootstrap")
    if failure_class == "network_connectivity":
        return dict(error="connection timed out", failed_critical_check=False, failed_stage="agent_execution")
    if failure_class == "model_protocol_compatibility":
        return dict(error="invalid_request_error", failed_critical_check=False, failed_stage="agent_execution")
    if failure_class == "runtime_execution":
        return dict(error="process exited with code 127", failed_critical_check=False, failed_stage="agent_execution")
    return dict(error="", failed_critical_check=False, failed_stage="unknown")


@pytest.mark.parametrize("failure_class", FAILURE_CLASSES)
def test_all_failure_classes_produce_valid_codes(failure_class):
    """Every failure_class maps to a non-empty failure_code."""
    kwargs = _failure_seed(failure_class)
    failure = classify_runtime_failure(**kwargs)
    assert failure.failure_class == failure_class, f"expected {failure_class!r}, got {failure.failure_class!r}"
    assert failure.failure_code
    assert len(failure.failure_code) > 0


def test_local_execution_timeout_classifies_as_agent_execution_timeout():
    """Container OpenCode command timeout in agent_execution stage → agent.execution_timeout."""
    failure = classify_runtime_failure(
        error="Container OpenCode command timed out after 300s",
        failed_critical_check=False,
        failed_stage="agent_execution",
    )
    assert failure.failure_class == "agent_execution"
    assert failure.failure_code == "agent.execution_timeout"


def test_true_network_timeout_classifies_as_network_connectivity():
    """A connection-level timeout outside agent_execution → network_connectivity."""
    failure = classify_runtime_failure(
        error="connection timed out",
        failed_critical_check=False,
        failed_stage="environment_bootstrap",
    )
    assert failure.failure_class == "network_connectivity"
    assert failure.failure_code == "network.request_failed"


def test_critical_check_takes_precedence_over_error_text():
    failure = classify_runtime_failure(
        error="connection error",
        failed_critical_check=True,
        failed_stage="deterministic_checks",
    )
    assert failure.failure_class == "deterministic_checks"


def test_signature_is_sha256_based():
    """signature must embed the SHA256 fingerprint of the failure."""
    failure = classify_runtime_failure(
        error="test",
        failed_critical_check=False,
        failed_stage="agent_execution",
    )
    # signature format is "{class}:{stage}:{hex16}" - last 16 chars are the hash
    hex_part = failure.signature.split(":")[-1]
    assert len(hex_part) == 16
    assert all(c in "0123456789abcdef" for c in hex_part)


def test_runtime_failure_to_dict_contains_all_fields():
    """to_dict() must return all required classification fields."""
    failure = classify_runtime_failure(
        error="test",
        failed_critical_check=False,
        failed_stage="agent_execution",
    )
    d = failure.to_dict()
    assert "failure_class" in d
    assert "failure_code" in d
    assert "classification_confidence" in d
    assert "primary_stage" in d
    assert "failure_fingerprint" in d


# ---------------------------------------------------------------------------
# Task 5.3 — Compatibility drift signals
# ---------------------------------------------------------------------------


def test_no_hardcoded_entity_ids_in_runtime_diagnostics():
    """runtime_diagnostics.py must not contain hardcoded nids, uids, or entity IDs."""
    import nichebench.execution.diagnostics.trace as rd

    source = Path(rd.__file__).read_text()
    assert not _contains_drupal_ids(source)


def test_no_provider_specific_model_names_in_source():
    """runtime_diagnostics.py must not reference provider-specific model names."""
    import nichebench.execution.diagnostics.trace as rd

    source = Path(rd.__file__).read_text()
    forbidden = ["gpt-", "claude-", "qwen", "llama"]
    for token in forbidden:
        assert token not in source.lower(), f"provider model name {token!r} found"


def test_trace_payload_contains_no_hardcoded_paths():
    """Trace payload must not contain hardcoded absolute paths."""
    trace = RuntimeTrace(test_id="dt")
    trace.stage_start("config_resolution")
    trace.stage_end("config_resolution", "passed")
    trace.stage_start("agent_execution")
    trace.stage_end("agent_execution", "failed", {"error": "bad call"})
    payload = trace.finalize()

    payload_str = str(payload)
    assert "/workspaces/" not in payload_str
    assert "/nichebench/" not in payload_str
    assert "/home/" not in payload_str


# ---------------------------------------------------------------------------
# Task 5.4 — Cleanup invariants
# ---------------------------------------------------------------------------


def test_cleanup_stage_records_failure_result():
    """A failed cleanup stage must appear as 'failed' in the trace."""
    trace = RuntimeTrace(test_id="dt")
    for stage in RUNTIME_STAGES:
        trace.stage_start(stage)
        result = "failed" if stage == "cleanup" else "passed"
        trace.stage_end(stage, result, {"error": "ddev stop timed out"} if stage == "cleanup" else None)

    payload = trace.finalize()
    cleanup = next(s for s in payload["stages"] if s["stage"] == "cleanup")
    assert cleanup["status"] == "failed"


def test_first_failed_stage_returns_earliest_failed_stage():
    """first_failed_stage must return the first stage with status 'failed'."""
    trace = RuntimeTrace(test_id="dt")
    trace.stage_start("config_resolution")
    trace.stage_end("config_resolution", "passed")
    trace.stage_start("workspace_setup")
    trace.stage_end("workspace_setup", "failed", {"error": "disk full"})
    trace.stage_start("environment_bootstrap")
    trace.stage_end("environment_bootstrap", "passed")

    payload = trace.finalize()
    assert first_failed_stage(payload) == "workspace_setup"


def test_first_failed_stage_returns_none_when_no_failures():
    """first_failed_stage returns None when all stages passed."""
    trace = RuntimeTrace(test_id="dt")
    for stage in RUNTIME_STAGES:
        trace.stage_start(stage)
        trace.stage_end(stage, "passed")

    payload = trace.finalize()
    assert first_failed_stage(payload) is None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_DJANGO_ID_PATTERN = r"\b(nid|uid|eid)\s*[=:]\s*\d{3,}"


def _contains_drupal_ids(text: str) -> bool:
    import re

    return bool(re.search(_DJANGO_ID_PATTERN, text, re.IGNORECASE))


# ---------------------------------------------------------------------------
# Infrastructure failures must not be scored as model failures
# ---------------------------------------------------------------------------


def test_harness_cli_flag_error_is_infrastructure():
    from nichebench.execution.diagnostics.trace import is_infrastructure_failure

    assert is_infrastructure_failure("runtime_execution", "Unrecognized flag: --pure in command opencode run")


def test_image_build_and_credentials_errors_are_infrastructure():
    from nichebench.execution.diagnostics.trace import is_infrastructure_failure

    assert is_infrastructure_failure("runtime_execution", "Failed to build ddev-capable image")
    assert is_infrastructure_failure("runtime_execution", "error getting credentials - err: exit status 1")


def test_model_protocol_failure_is_not_infrastructure():
    from nichebench.execution.diagnostics.trace import is_infrastructure_failure

    assert not is_infrastructure_failure("model_protocol_compatibility", "invalid_request_error")


# ---------------------------------------------------------------------------
# Stage-aware infrastructure classification
# ---------------------------------------------------------------------------

# Markers that identify a known harness/configuration problem.
CONFIG_ERROR_MARKERS = [
    "runtime_container_image must be configured",
    "cannot connect to the docker daemon",
    "no such file or directory: 'docker'",
    "docker: not found",
    "api key missing",
    "missing api key",
    "pull access denied",
    "unauthorized",
    "image not found",
    "no such image",
    "failed to build",
    "error getting credentials",
    "permission denied",
]

# Stages the harness owns before the model acts: a failure here can never be
# a model-quality failure.
SETUP_STAGES = [
    "config_resolution",
    "workspace_setup",
    "environment_bootstrap",
    "image_build",
    "artifact_finalization",
]


@pytest.mark.parametrize("marker", CONFIG_ERROR_MARKERS)
def test_known_config_marker_is_infrastructure(marker):
    """Every known configuration marker is classified as infrastructure."""
    from nichebench.execution.diagnostics.trace import is_infrastructure_failure

    assert is_infrastructure_failure("runtime_execution", marker)


@pytest.mark.parametrize("marker", CONFIG_ERROR_MARKERS)
def test_known_config_marker_is_infrastructure_regardless_of_case(marker):
    """Marker matching is case-insensitive."""
    from nichebench.execution.diagnostics.trace import is_infrastructure_failure

    assert is_infrastructure_failure("runtime_execution", marker.upper())


@pytest.mark.parametrize("stage", SETUP_STAGES)
def test_setup_stage_failure_is_infrastructure(stage):
    """A failure in a harness-owned setup stage is infrastructure."""
    from nichebench.execution.diagnostics.trace import is_infrastructure_failure

    assert is_infrastructure_failure("runtime_execution", "something went wrong", failed_stage=stage)


@pytest.mark.parametrize("stage", SETUP_STAGES)
def test_setup_stage_failure_is_infrastructure_even_for_unknown_class(stage):
    """The stage alone is enough — no marker text required."""
    from nichebench.execution.diagnostics.trace import is_infrastructure_failure

    assert is_infrastructure_failure("unknown", "", failed_stage=stage)


def test_deterministic_checks_failure_is_not_automatically_infrastructure():
    """A critical check failure is a model failure and stays scored."""
    from nichebench.execution.diagnostics.trace import classify_runtime_failure, is_infrastructure_failure

    failure = classify_runtime_failure(
        error="expected file to exist",
        failed_critical_check=True,
        failed_stage="deterministic_checks",
    )
    assert not is_infrastructure_failure(
        failure.failure_class,
        "expected file to exist",
        failed_stage="deterministic_checks",
    )


def test_agent_execution_model_error_is_not_infrastructure():
    """A genuine agent/model failure during agent_execution stays scored."""
    from nichebench.execution.diagnostics.trace import classify_runtime_failure, is_infrastructure_failure

    error = "opencode exited with code 1 after 3 turns"
    failure = classify_runtime_failure(
        error=error,
        failed_critical_check=False,
        failed_stage="agent_execution",
    )
    assert not is_infrastructure_failure(failure.failure_class, error, failed_stage="agent_execution")


def test_model_protocol_class_alone_is_not_infrastructure():
    """The model-protocol class on its own never marks a failure as infra."""
    from nichebench.execution.diagnostics.trace import is_infrastructure_failure

    assert not is_infrastructure_failure("model_protocol_compatibility", "invalid_request_error")
    assert not is_infrastructure_failure(
        "model_protocol_compatibility",
        "invalid_request_error",
        failed_stage="agent_execution",
    )


def test_known_config_marker_wins_over_model_protocol_class():
    """A config marker stays decisive even when the class heuristic misfires.

    ``classify_runtime_failure`` labels any error text mentioning "tool" as a
    model-protocol mismatch, so a broken harness must not be scored against
    the model just because of that substring.
    """
    from nichebench.execution.diagnostics.trace import classify_runtime_failure, is_infrastructure_failure

    error = "unauthorized: authentication required while pulling the tool image"
    failure = classify_runtime_failure(
        error=error,
        failed_critical_check=False,
        failed_stage="agent_execution",
    )
    assert is_infrastructure_failure(failure.failure_class, error, failed_stage="agent_execution")


def test_failure_shortcut_marks_harness_error_as_config_error():
    from nichebench.core.datamodel import TestCaseSpec
    from nichebench.execution.result import TestResult
    from nichebench.execution.runtime.executor.failure_shortcut import apply_failure_shortcut

    result = TestResult(
        "drupal_runtime",
        "runtime",
        TestCaseSpec(id="rt", type="runtime", raw={}),
        "model/x",
        "judge/y",
    )
    trace = RuntimeTrace(test_id="rt")
    apply_failure_shortcut(
        result=result,
        catastrophic_reason="Unrecognized flag: --pure in command opencode run",
        diagnostics_enabled=True,
        runtime_artifacts={},
        trace=trace,
    )
    assert result.passed is False
    assert result.error_kind == "config_error"
    assert result.judge_output["error_kind"] == "config_error"


def _runtime_result(test_id: str = "rt"):
    from nichebench.core.datamodel import TestCaseSpec
    from nichebench.execution.result import TestResult

    return TestResult(
        "drupal_runtime",
        "runtime",
        TestCaseSpec(id=test_id, type="runtime", raw={}),
        "model/x",
        "judge/y",
    )


def test_failure_shortcut_uses_trace_failed_stage_for_classification():
    """A failure recorded in a setup stage is excluded from model scores."""
    from nichebench.execution.runtime.executor.failure_shortcut import apply_failure_shortcut

    result = _runtime_result()
    trace = RuntimeTrace(test_id="rt")
    trace.stage_start("environment_bootstrap")
    trace.stage_end("environment_bootstrap", "failed", {"error": "boom"})

    apply_failure_shortcut(
        result=result,
        catastrophic_reason="boom",
        diagnostics_enabled=True,
        runtime_artifacts={},
        trace=trace,
    )
    assert result.error_kind == "config_error"
    assert result.judge_output["error_kind"] == "config_error"


def test_failure_shortcut_accepts_explicit_failed_stage():
    """An explicit failed_stage overrides the trace-derived stage."""
    from nichebench.execution.runtime.executor.failure_shortcut import apply_failure_shortcut

    result = _runtime_result()
    trace = RuntimeTrace(test_id="rt")

    apply_failure_shortcut(
        result=result,
        catastrophic_reason="boom",
        diagnostics_enabled=True,
        runtime_artifacts={},
        trace=trace,
        failed_stage="workspace_setup",
    )
    assert result.error_kind == "config_error"
    assert result.judge_output["error_kind"] == "config_error"


def test_failure_shortcut_keeps_agent_execution_model_failure_scored():
    """An agent-execution model failure is not excluded from model scores."""
    from nichebench.execution.runtime.executor.failure_shortcut import apply_failure_shortcut

    result = _runtime_result()
    trace = RuntimeTrace(test_id="rt")

    apply_failure_shortcut(
        result=result,
        catastrophic_reason="opencode exited with code 1 after 3 turns",
        diagnostics_enabled=True,
        runtime_artifacts={},
        trace=trace,
        failed_stage="agent_execution",
    )
    assert result.passed is False
    assert result.error_kind is None
    assert "error_kind" not in result.judge_output


def test_handle_exception_marks_setup_stage_failure_as_config_error():
    """An exception in a setup stage is excluded from model-quality averages."""
    from nichebench.execution.runtime.executor.stages import handle_exception

    result = _runtime_result()
    trace = RuntimeTrace(test_id="rt")
    trace.stage_start("environment_bootstrap")

    handle_exception(
        trace=trace,
        current_stage="environment_bootstrap",
        result=result,
        workspace=None,
        runtime_timeout_seconds=60,
        keep_workspace=False,
        use_runtime_workspace=False,
        diagnostics_enabled=True,
        exc=RuntimeError("boom"),
    )
    assert result.passed is False
    assert result.error_kind == "config_error"
    assert result.judge_output["error_kind"] == "config_error"


def test_handle_exception_marks_config_marker_failure_as_config_error():
    """A known configuration marker in the exception text is excluded."""
    from nichebench.execution.runtime.executor.stages import handle_exception

    result = _runtime_result()
    trace = RuntimeTrace(test_id="rt")
    trace.stage_start("agent_execution")

    handle_exception(
        trace=trace,
        current_stage="agent_execution",
        result=result,
        workspace=None,
        runtime_timeout_seconds=60,
        keep_workspace=False,
        use_runtime_workspace=False,
        diagnostics_enabled=True,
        exc=RuntimeError("runtime_container_image must be configured"),
    )
    assert result.error_kind == "config_error"
    assert result.judge_output["error_kind"] == "config_error"


def test_handle_exception_keeps_agent_execution_model_failure_scored():
    """A genuine agent/model failure during agent_execution stays scored."""
    from nichebench.execution.runtime.executor.stages import handle_exception

    result = _runtime_result()
    trace = RuntimeTrace(test_id="rt")
    trace.stage_start("agent_execution")

    handle_exception(
        trace=trace,
        current_stage="agent_execution",
        result=result,
        workspace=None,
        runtime_timeout_seconds=60,
        keep_workspace=False,
        use_runtime_workspace=False,
        diagnostics_enabled=True,
        exc=RuntimeError("opencode exited with code 1 after 3 turns"),
    )
    assert result.passed is False
    assert result.error_kind is None
    assert "error_kind" not in result.judge_output


def test_lock_timeout_messages_are_infrastructure():
    from nichebench.execution.diagnostics.trace import is_infrastructure_failure

    assert is_infrastructure_failure("runtime_execution", "Timed out waiting for the image build lock")
    assert is_infrastructure_failure("runtime_execution", "Timed out waiting for the DDEV start lock")


# ---------------------------------------------------------------------------
# Watchdog stalls: positive evidence required before excluding as infrastructure
# ---------------------------------------------------------------------------

# The two exact watchdog markers and the failure code each must produce.
_WATCHDOG_CASES = [
    ("[WATCHDOG:stop-idle]", "agent.did_not_exit"),
    ("[WATCHDOG:inactivity]", "agent.execution_stalled"),
]

# Loose infra text that must lose to an exact watchdog marker when both land
# in the same attempt's error text: a ddev/drush echo, a network error, a
# permission complaint.
_WATCHDOG_LOOSE_TEXTS = [
    "ddev drush cr failed",
    "network unreachable",
    "permission denied",
]


@pytest.mark.parametrize("marker,expected_code", _WATCHDOG_CASES)
@pytest.mark.parametrize("loose_text", _WATCHDOG_LOOSE_TEXTS)
def test_watchdog_marker_beats_loose_infra_text(marker, loose_text, expected_code):
    """Mixed watchdog + infra text classifies as a stall and stays scored."""
    from nichebench.execution.diagnostics.trace import is_infrastructure_failure

    error = f"{marker} {loose_text} during the agent run"
    failure = classify_runtime_failure(
        error=error,
        failed_critical_check=False,
        failed_stage="agent_execution",
    )
    assert failure.failure_class == "agent_execution"
    assert failure.failure_code == expected_code
    assert not is_infrastructure_failure(failure.failure_class, error, failed_stage="agent_execution")


@pytest.mark.parametrize("marker,expected_code", _WATCHDOG_CASES)
def test_watchdog_text_in_setup_stage_still_excluded(marker, expected_code):
    """Trusted setup-stage evidence keeps excluding the row (positive contrast)."""
    from nichebench.execution.diagnostics.trace import is_infrastructure_failure

    error = f"{marker} ddev drush cr failed: permission denied"
    failure = classify_runtime_failure(
        error=error,
        failed_critical_check=False,
        failed_stage="environment_bootstrap",
    )
    assert failure.failure_code == expected_code
    assert is_infrastructure_failure(failure.failure_class, error, failed_stage="environment_bootstrap")


@pytest.mark.parametrize("marker,expected_code", _WATCHDOG_CASES)
def test_watchdog_mixed_text_shortcut_route_stays_scored(marker, expected_code):
    """Catastrophic-failure route: a mixed watchdog stall is never config_error."""
    from nichebench.execution.runtime.artifacts.failure_detection import detect_catastrophic_failure
    from nichebench.execution.runtime.executor.failure_shortcut import apply_failure_shortcut

    result = _runtime_result()
    trace = RuntimeTrace(test_id="rt")
    log = "ddev drush cr failed: permission denied" + " " * 200 + marker
    reason = detect_catastrophic_failure(log, None, None)
    assert reason is not None
    apply_failure_shortcut(
        result=result,
        catastrophic_reason=reason,
        diagnostics_enabled=True,
        runtime_artifacts={},
        trace=trace,
        failed_stage="agent_execution",
    )
    assert result.passed is False
    assert result.error_kind is None
    assert "error_kind" not in result.judge_output
    assert result.judge_output["failure_code"] == expected_code


@pytest.mark.parametrize("marker", [m for m, _ in _WATCHDOG_CASES])
def test_watchdog_mixed_text_exception_route_stays_scored(marker):
    """Exception route: the same mixed text through handle_exception stays scored."""
    from nichebench.execution.runtime.executor.stages import handle_exception

    result = _runtime_result()
    trace = RuntimeTrace(test_id="rt")
    trace.stage_start("agent_execution")
    handle_exception(
        trace=trace,
        current_stage="agent_execution",
        result=result,
        workspace=None,
        runtime_timeout_seconds=60,
        keep_workspace=False,
        use_runtime_workspace=False,
        diagnostics_enabled=True,
        exc=RuntimeError(f"{marker} ddev drush cr failed: network unreachable (permission denied)"),
    )
    assert result.passed is False
    assert result.error_kind is None
    assert "error_kind" not in result.judge_output
