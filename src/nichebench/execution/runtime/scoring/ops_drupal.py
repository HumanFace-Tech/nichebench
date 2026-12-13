"""Runtime scoring: Drupal / Drush check operations.

Owner: scoring package — ops layer.
Boundary: all check operations that require ``ddev drush`` or a drush binary.
These operations run inside the DDEV container environment.

Supported check types
---------------------
drush_output_contains    — run a drush command and check its combined output.
drush_status_field       — read a drush core:status field and match against a regex.
drush_watchdog_clean     — check watchdog for recent PHP errors.
drush_config_status_clean — verify Drupal config is in sync.
drush_pm_enabled         — verify a Drupal module is enabled.
"""

import contextlib
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from nichebench.execution.cancellation import CancellationToken, OperationCancelled, current_scope, current_token

# Poll interval for the cancellation-aware command runner: how often the
# bound cancellation token is observed while the child is alive.  Matches
# the cage command runner so both stop within the same latency.
_CANCEL_POLL_SECONDS = 0.25

# Grace between terminate and kill (and for the final reap) when a command
# is stopped early — mirrors the cage stream-drain timeout.
_TERMINATE_GRACE_SECONDS = 5.0


def _terminate_owned_process(proc: "subprocess.Popen[str]") -> Tuple[str, str]:
    """Stop and reap only the process this module started.

    Escalates ``terminate`` → ``kill`` on a grace timeout and always
    collects whatever the child produced, so a cancelled or timed-out
    command still contributes its partial stdout/stderr.  Never signals any
    other process (no process-group kill): only ``proc`` was started here.
    """
    with contextlib.suppress(Exception):
        proc.terminate()
    for attempt in range(2):
        try:
            stdout, stderr = proc.communicate(timeout=_TERMINATE_GRACE_SECONDS)
            return stdout or "", stderr or ""
        except subprocess.TimeoutExpired:
            if attempt:
                break
            # The child ignored terminate: escalate once, then reap.
            with contextlib.suppress(Exception):
                proc.kill()
        except Exception:  # noqa: BLE001 - the command is over either way
            break
    return "", ""


def _run_command_with_token(
    run_cmd: Any,
    workspace_path: Path,
    timeout: int,
    token: CancellationToken,
) -> Dict[str, Any]:
    """Run a command through ``Popen`` so the cancellation token can be polled.

    Used only when the calling thread belongs to a cancellable run (the
    parallel executor binds the scope to its workers).  The child is polled
    in short ``communicate`` slices — the same pattern as the cage command
    runner — so a cancelled run stops the drush/ddev command it started
    instead of blocking until the hard timeout.

    The result dicts, the ``CalledProcessError``/``FileNotFoundError``
    translations, and the ``subprocess.TimeoutExpired`` propagation are
    identical to the ``subprocess.run`` path; on cancellation only the
    process started here is terminated and reaped, and its partial output is
    attached to the ``OperationCancelled`` for the run log.
    """
    if token.cancelled:
        # A cancelled run must not start the command at all.
        raise OperationCancelled(token.reason)

    # A signal landing between ``Popen`` returning and ``proc`` being bound
    # would unwind with no handle to stop the child (the same window the
    # cage command runner guards): defer it across the spawn.
    scope = current_scope()
    spawn_region: contextlib.AbstractContextManager[Any]
    if scope is None or threading.current_thread() is not threading.main_thread():
        spawn_region = contextlib.nullcontext()
    else:
        spawn_region = scope.defer_signals()
    proc: Optional["subprocess.Popen[str]"] = None
    child_stopped = False
    try:
        # Spawn and deferral both live inside this cleanup-protected region:
        # a signal parked by ``spawn_region`` raises when the region exits —
        # after ``proc`` is bound — so the handlers below still stop the
        # child instead of unwinding past them and leaking the handle.
        with spawn_region:
            try:
                proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                    run_cmd,
                    cwd=workspace_path,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            except FileNotFoundError:
                return {
                    "passed": False,
                    "message": "ddev command not found",
                    "stdout": "",
                    "stderr": "ddev command not found",
                    "returncode": 127,
                }
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                stdout_text, stderr_text = proc.communicate(timeout=min(remaining, _CANCEL_POLL_SECONDS))
            except subprocess.TimeoutExpired:
                if token.cancelled:
                    partial_stdout, partial_stderr = _terminate_owned_process(proc)
                    child_stopped = True
                    cancelled = OperationCancelled(token.reason)
                    # Keep the partial output so the caller can write a run log.
                    cancelled.partial_stdout = partial_stdout
                    cancelled.partial_stderr = partial_stderr
                    raise cancelled from None
                continue
            if proc.returncode == 0:
                return {
                    "passed": True,
                    "message": stdout_text or "Command passed",
                    "stdout": stdout_text,
                    "stderr": stderr_text,
                    "returncode": proc.returncode,
                }
            return {
                "passed": False,
                "message": f"Command failed: {stderr_text or stdout_text}",
                "stdout": stdout_text,
                "stderr": stderr_text,
                "returncode": proc.returncode,
            }
        # Deadline elapsed: stop and reap the owned child, then propagate
        # the timeout exactly like ``subprocess.run`` does.
        stdout_text, stderr_text = _terminate_owned_process(proc)
        child_stopped = True
        raise subprocess.TimeoutExpired(run_cmd, timeout, output=stdout_text, stderr=stderr_text)
    except OperationCancelled as exc:
        # Only the token-cancel branch above stops the child before raising;
        # a signal-raised OperationCancelled (a real SIGTERM on the main
        # thread) has not, so stop the child here instead of assuming the
        # cleanup already happened.  ``proc`` can still be None when the
        # signal was parked before the spawn bound a handle — then there is
        # nothing to reap.
        if proc is not None and not child_stopped:
            exc.partial_stdout, exc.partial_stderr = _terminate_owned_process(proc)
        raise
    except BaseException as exc:
        # An interrupt (or any other unwinding exception) must not leave the
        # child alive: stop and reap it before propagating, and keep whatever
        # it produced so the caller can still write a run log.
        if proc is not None and not child_stopped:
            partial_stdout, partial_stderr = _terminate_owned_process(proc)
            setattr(exc, "partial_stdout", partial_stdout)
            setattr(exc, "partial_stderr", partial_stderr)
        raise


def _make_run_command(workspace_path: Path, command_timeout_seconds: int) -> Callable[[Any], Dict[str, Any]]:
    """Return a command-runner closure bound to a specific workspace and timeout.

    Without a bound cancellation token the historical ``subprocess.run`` call
    is used unchanged.  When the calling thread belongs to a cancellable run
    (the parallel executor binds the scope to its workers), the command runs
    through ``Popen`` instead so the token can be observed while the child is
    alive (see :func:`_run_command_with_token`).
    """

    def _run_command(cmd: Any) -> Dict[str, Any]:
        """Run a command and return stdout/stderr plus pass/fail metadata.

        ``subprocess.TimeoutExpired`` is deliberately not caught here: an
        infrastructure timeout must propagate to the existing runtime failure
        handling (which classifies it as a config error, excluded from
        averages) instead of being scored as a failed check.
        """
        run_cmd = ["ddev", "exec", "--", cmd] if isinstance(cmd, str) else cmd
        timeout = max(command_timeout_seconds, 1)
        token = current_token()
        if token is not None:
            return _run_command_with_token(run_cmd, workspace_path, timeout, token)
        try:
            result = subprocess.run(
                run_cmd,
                cwd=workspace_path,
                capture_output=True,
                text=True,
                check=True,
                timeout=timeout,
            )
            return {
                "passed": True,
                "message": result.stdout or "Command passed",
                "stdout": result.stdout,
                "stderr": result.stderr,
                "returncode": result.returncode,
            }
        except subprocess.CalledProcessError as e:
            return {
                "passed": False,
                "message": f"Command failed: {e.stderr or e.stdout}",
                "stdout": e.stdout,
                "stderr": e.stderr,
                "returncode": e.returncode,
            }
        except FileNotFoundError:
            return {
                "passed": False,
                "message": "ddev command not found",
                "stdout": "",
                "stderr": "ddev command not found",
                "returncode": 127,
            }

    return _run_command


def op_drush_output_contains(
    workspace_path: Path,
    drush_cmd: Optional[List[str]],
    command_timeout_seconds: int,
    spec: Dict[str, Any],
) -> Tuple[bool, str]:
    """Run a drush command and check its combined output for a regex pattern."""
    if not drush_cmd:
        return False, "Drush/DDEV not available"

    run_cmd = _make_run_command(workspace_path, command_timeout_seconds)
    result = run_cmd(drush_cmd + shlex.split(str(spec["command"])))
    combined = str(result.get("stdout", "")) + str(result.get("stderr", ""))
    pattern = str(spec["contains"])
    if re.search(pattern, combined):
        return True, f"Output matches '{pattern}'"
    return False, f"Output does not match '{pattern}'. Output: {combined[:200]}..."


def op_drush_status_field(
    workspace_path: Path,
    drush_cmd: Optional[List[str]],
    command_timeout_seconds: int,
    spec: Dict[str, Any],
) -> Tuple[bool, str]:
    """Read a drush core:status field and match its value against a regex."""
    if not drush_cmd:
        return False, "Drush/DDEV not available"

    field = str(spec["field"])
    matches = str(spec["matches"])
    run_cmd = _make_run_command(workspace_path, command_timeout_seconds)
    result = run_cmd(drush_cmd + ["core:status", f"--field={field}"])
    value = str(result.get("stdout", "")).strip()
    if re.search(matches, value):
        return True, f"Field '{field}' value '{value}' matches '{matches}'"
    return False, f"Field '{field}' value '{value}' does not match '{matches}'"


def op_drush_watchdog_clean(
    workspace_path: Path,
    drush_cmd: Optional[List[str]],
    command_timeout_seconds: int,
    spec: Dict[str, Any],
) -> Tuple[bool, str]:
    """Check watchdog for recent PHP errors (severity=3, type=php)."""
    del spec  # No parameters needed beyond the fixed watchdog query.
    if not drush_cmd:
        return False, "Drush/DDEV not available"

    run_cmd = _make_run_command(workspace_path, command_timeout_seconds)
    result = run_cmd(drush_cmd + ["watchdog:show", "--count=50", "--severity=3", "--type=php"])
    combined = str(result.get("stdout", "")) + str(result.get("stderr", ""))
    if re.search(r"error|fatal|exception", combined, re.IGNORECASE):
        return False, f"PHP errors found in watchdog: {combined[:200]}..."
    return True, "No PHP errors in watchdog"


def op_drush_config_status_clean(
    workspace_path: Path,
    drush_cmd: Optional[List[str]],
    command_timeout_seconds: int,
    spec: Dict[str, Any],
) -> Tuple[bool, str]:
    """Verify Drupal config is in sync (no differences)."""
    del spec  # No parameters needed beyond the fixed config:status command.
    if not drush_cmd:
        return False, "Drush/DDEV not available"

    run_cmd = _make_run_command(workspace_path, command_timeout_seconds)
    result = run_cmd(drush_cmd + ["config:status"])
    combined = str(result.get("stdout", "")) + str(result.get("stderr", ""))
    if not combined.strip() or "No differences" in combined:
        return True, "Config is in sync"
    return False, "Config is out of sync"


def op_drush_pm_enabled(
    workspace_path: Path,
    drush_cmd: Optional[List[str]],
    command_timeout_seconds: int,
    spec: Dict[str, Any],
) -> Tuple[bool, str]:
    """Verify a Drupal module is enabled."""
    if not drush_cmd:
        return False, "Drush/DDEV not available"

    module = str(spec["module"])
    run_cmd = _make_run_command(workspace_path, command_timeout_seconds)
    result = run_cmd(drush_cmd + ["pm:list", "--status=enabled", f"--filter={module}", "--format=json"])
    if module in str(result.get("stdout", "")):
        return True, f"Module '{module}' is enabled"
    return False, f"Module '{module}' is not enabled"
