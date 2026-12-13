"""Parallel execution helpers for NicheBench test execution.

This module owns:
    - ThreadSafeRunner: lock-protected progress runner proxy for ThreadPoolExecutor
    - execute_tests_parallel: parallel/sequential test execution driver

This module does NOT own:
    - TestExecutor orchestration (see orchestrator.py)
    - Category routing (see dispatch.py)
    - Result persistence (see persistence.py)
    - Summary aggregation (see summary.py)
"""

import sys
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, as_completed
from threading import Lock
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple

from nichebench.execution.cancellation import (
    CancellationScope,
    OperationCancelled,
    clear_current_scope,
    set_current_scope,
)
from nichebench.execution.result import TestResult

if TYPE_CHECKING:
    from nichebench.cli.rich_views.run_views import LiveTestRunner

# Grace window during which repeated signals stay absorbed while an
# interrupted run tears down (executor shutdown + result drain): within the
# window a second SIGINT/SIGTERM cannot abort the cleanup or change the exit
# code of the first one.  After the window — or on a repeat of the repeat —
# the handler force-escapes instead of waiting forever on a worker blocked in
# an uninterruptible call (see ``suppress_signal_exceptions``).
_CLEANUP_SIGNAL_GRACE_SECONDS = 10.0


class ThreadSafeRunner:
    """Lock-protected progress runner proxy for use in ThreadPoolExecutor.

    Each parallel worker gets its own ThreadSafeRunner that serializes status
    updates through a shared progress lock so the CLI display stays coherent.
    """

    def __init__(self, original_runner: Any, lock: Lock, worker_id: int, test_index: int, total_tests: int):
        """Initialize the thread-safe runner.

        Args:
            original_runner: The underlying LiveTestRunner to proxy.
            lock: Shared Lock for serializing updates.
            worker_id: Worker identifier for parallel display.
            test_index: Index of the current test case.
            total_tests: Total number of test cases.
        """
        self._original = original_runner
        self._lock = lock
        self._worker_id = worker_id
        self._test_index = test_index
        self._total_tests = total_tests

    def update_test_status(self, message: str, step: int) -> None:
        """Update test status in a thread-safe manner.

        Args:
            message: Status message (may contain emoji prefix).
            step: Current step number.
        """
        with self._lock:
            test_id = "test"
            if "🧪" in message:
                parts = message.split("🧪")
                if len(parts) > 1:
                    test_part = parts[1].split("[/yellow]")[0].strip()
                    test_id = test_part

            if "Running MUT" in message:
                status = "Running MUT"
            elif "Running Judge" in message:
                status = "Running Judge"
            else:
                status = "Processing"

            self._original.update_worker_status(self._worker_id, test_id, status, step)

    def advance_progress(self, amount: int) -> None:
        """No-op in thread-safe context; progress is advanced by the main thread."""


def create_thread_safe_runner(
    runner: Any, lock: Lock, parallelism: int, test_index: int, total_tests: int
) -> Optional[ThreadSafeRunner]:
    """Create a lock-protected proxy runner for parallel execution.

    Args:
        runner: The underlying LiveTestRunner to proxy.
        lock: Shared Lock for serializing updates.
        parallelism: Maximum number of concurrent workers.
        test_index: Index of the current test case.
        total_tests: Total number of test cases.

    Returns:
        ThreadSafeRunner instance, or None if runner is None.
    """
    if not runner:
        return None

    worker_id = test_index % parallelism
    return ThreadSafeRunner(runner, lock, worker_id, test_index, total_tests)


def execute_tests_parallel(
    test_cases: List[Any],
    execute_test_fn: Callable[..., TestResult],
    parallelism: int,
    runner: Optional["LiveTestRunner"] = None,
    save_callback: Optional[Callable[[TestResult], None]] = None,
    summary_callback: Optional[Callable[[List[TestResult]], None]] = None,
    trials: int = 1,
    progress_lock: Optional[Lock] = None,
) -> List[TestResult]:
    """Execute multiple test cases with optional parallel workers.

    When ``parallelism == 1`` runs sequentially with early bail-out on
    harness-blocking failures.  Otherwise uses a ``ThreadPoolExecutor``
    to run tests concurrently; results are returned in original submission
    order.  ``save_callback`` and ``summary_callback`` are invoked after
    each result for incremental persistence.

    The call runs inside a cancellation scope: ``SIGINT`` and ``SIGTERM``
    cancel the scope (stopping the running cages and skipping the queued
    work items) and then unwind the call.  A cancelled run raises
    ``KeyboardInterrupt`` (``SIGINT``) or ``OperationCancelled``
    (``SIGTERM``) so the caller can report the interruption instead of a
    completed run.  While that interruption tears down (executor shutdown +
    result drain), repeated signals are absorbed for a short grace window so
    the cleanup finishes and the first signal keeps the exit code; after the
    window — or on a repeat of the repeat — they force-escape the wait so a
    worker blocked in an uninterruptible call cannot trap the user.

    Args:
        test_cases: List of TestCaseSpec objects to execute.
        execute_test_fn: Callable that executes a single test case.
        parallelism: Maximum concurrent workers (default 1).
        runner: Optional LiveTestRunner for progress display.
        save_callback: Optional callback invoked after each result for persistence.
        summary_callback: Optional callback invoked after each result for summary updates.
        trials: Number of times to run each test case (default 1).
        progress_lock: Optional shared lock for thread-safe progress updates.

    Returns:
        List of TestResult objects in original submission order.

    Raises:
        KeyboardInterrupt: The run was interrupted with ``SIGINT``.
        OperationCancelled: The run was interrupted with ``SIGTERM``.
    """
    if progress_lock is None:
        progress_lock = Lock()

    scope = CancellationScope()
    with scope:
        if parallelism == 1:
            return _execute_tests_sequential(
                test_cases=test_cases,
                execute_test_fn=execute_test_fn,
                runner=runner,
                save_callback=save_callback,
                summary_callback=summary_callback,
                trials=trials,
                scope=scope,
            )

        return _execute_tests_threaded(
            test_cases=test_cases,
            execute_test_fn=execute_test_fn,
            parallelism=parallelism,
            runner=runner,
            save_callback=save_callback,
            summary_callback=summary_callback,
            progress_lock=progress_lock,
            trials=trials,
            scope=scope,
        )


def _execute_tests_sequential(
    test_cases: List[Any],
    execute_test_fn: Callable[..., TestResult],
    runner: Optional["LiveTestRunner"] = None,
    save_callback: Optional[Callable[[TestResult], None]] = None,
    summary_callback: Optional[Callable[[List[TestResult]], None]] = None,
    trials: int = 1,
    scope: Optional[CancellationScope] = None,
) -> List[TestResult]:
    """Sequential test execution with early bail-out on harness-blocking failures.

    The cancellation token is checked before every test case so an
    interrupted run does not start the next task.  A test that is already
    running is stopped by the interrupt itself (the sequential path runs in
    the main thread, which is where the signal handler fires).  Persisting a
    result happens inside a signal-deferral region: a signal landing in the
    append/save/summary block completes the record first and raises when the
    block exits.
    """
    if scope is None:
        scope = CancellationScope()

    sequential_results: List[TestResult] = []
    harness_failed = False

    for trial_num in range(trials):
        if harness_failed:
            break
        for test_case in test_cases:
            scope.token.raise_if_cancelled()
            if runner:
                runner.start_test(test_case.id)

            # Bind the cancellation scope to this thread so the runtime code
            # (cage, workspace) can reach the token of this run.
            set_current_scope(scope)
            try:
                result = execute_test_fn(test_case, runner, trial=trial_num)
            finally:
                clear_current_scope()
            result.trial = trial_num + 1
            result.trials_total = trials
            # Persist as one unit: a signal landing inside this block is
            # deferred until the append, the incremental save, and the summary
            # update have all run, so the interruption can never leave a
            # half-recorded result behind.
            with scope.defer_signals():
                sequential_results.append(result)
                if save_callback:
                    save_callback(result)
                if summary_callback:
                    summary_callback(sequential_results)

            if runner:
                runner.finish_test(test_case.id, result.passed, result.error)

            if _is_harness_blocking_failure(result):
                harness_failed = True
                break

    return sequential_results


def _execute_tests_threaded(
    test_cases: List[Any],
    execute_test_fn: Callable[..., TestResult],
    parallelism: int,
    runner: Optional["LiveTestRunner"] = None,
    save_callback: Optional[Callable[[TestResult], None]] = None,
    summary_callback: Optional[Callable[[List[TestResult]], None]] = None,
    progress_lock: Optional[Lock] = None,
    trials: int = 1,
    scope: Optional[CancellationScope] = None,
) -> List[TestResult]:
    """Parallel test execution using ThreadPoolExecutor.

    Each (test_case, trial) pair is treated as a separate work item so the
    threaded path produces the same number of ``TestResult`` objects as the
    sequential path.  ``result.trial`` and ``result.trials_total`` are stamped
    before persisting so that downstream summary/categorization code is
    consistent across execution modes.

    Cancellation is cooperative: a cancelled scope makes the queued work items
    start-and-return-immediately, and the running workers stop when they
    observe the token.  The worker boundary checks the token again after
    execution (and on an ordinary exception): outcomes produced after the
    cancellation was requested are dropped, so an interruption can never
    become a scored row, while futures that finished before the cancellation
    keep their result and are persisted by the loop or the interruption
    drain.  Submission runs inside the interruption handler's reach: each
    future is registered atomically with its submission under a
    signal-deferral region, so an interruption during the submission window
    still leaves a complete futures mapping for the drain.  Recording a
    result and acknowledging its future run inside a signal-deferral region
    so a signal cannot split the two.
    """
    if progress_lock is None:
        progress_lock = Lock()
    if scope is None:
        scope = CancellationScope()

    # Expand to (test_case, trial_num) work items.  trials=1 keeps one entry
    # per test case (matching the historical contract).
    work_items: List[Tuple[Any, int]] = []
    for test_case in test_cases:
        for trial_num in range(trials):
            work_items.append((test_case, trial_num))

    parallel_results: List[Optional[TestResult]] = [None] * len(work_items)
    completed_results: List[TestResult] = []

    def execute_with_index(index_and_work):
        index, (test_case, trial_num) = index_and_work
        # Bind the cancellation scope to this worker thread so the runtime
        # code (cage, workspace) can reach the token of this run.
        set_current_scope(scope)
        try:
            if scope.token.cancelled:
                # A queued work item must not start once the run was cancelled.
                return index, None
            safe_runner = create_thread_safe_runner(runner, progress_lock, parallelism, index, len(work_items))
            try:
                result = execute_test_fn(test_case, safe_runner, trial=trial_num)
            except Exception:  # noqa: BLE001
                # An ordinary exception raised after the cancellation was
                # requested is interruption fallout (e.g. a teardown error of
                # a killed subprocess), not a scored failure: drop it instead
                # of persisting it.  Errors raised before the cancellation
                # still propagate and become the usual failure envelope.
                if scope.token.cancelled:
                    return index, None
                raise
            # An outcome produced after the cancellation was requested cannot
            # be trusted either: drop it.  Futures that finished before the
            # cancellation keep their result and are persisted by the loop or
            # by the interruption drain.
            if scope.token.cancelled:
                return index, None
            return index, result
        finally:
            clear_current_scope()

    def record_result(index: int, result: TestResult) -> None:
        """Stamp, persist, and display a single completed result."""
        result.trial = getattr(result, "trial", 0) or 1
        result.trials_total = trials
        parallel_results[index] = result
        completed_results.append(result)

        if save_callback:
            with progress_lock:
                save_callback(result)

        if summary_callback:
            with progress_lock:
                summary_callback(list(completed_results))

        if runner:
            with progress_lock:
                worker_id = index % parallelism
                runner.finish_worker_test(worker_id, result.test_case.id, result.passed)
                runner.advance_progress(1)
                if runner.main_task is not None:
                    runner.progress.update(
                        runner.main_task,
                        description=f"[cyan]Running {runner.framework}/{runner.category}[/cyan] - "
                        f"✅ {runner.passed_tests} passed, ❌ {runner.failed_tests} failed",
                    )

    # The executor and the futures mapping are created outside any context
    # manager so the interruption handler and the ``finally`` below can
    # always reach them — and so a force escape never re-enters a blocking
    # ``__exit__`` shutdown that the escape just broke out of.
    executor = ThreadPoolExecutor(max_workers=parallelism)
    # The mapping starts empty and lives outside the ``try`` below so the
    # interruption handler can always reach it.  Futures are registered
    # one by one as they are submitted (inside a signal-deferral region),
    # so a signal landing anywhere in the submission window leaves a
    # complete mapping behind instead of stranding already-submitted
    # futures that the drain would otherwise never see.
    future_to_index: Dict[Future, int] = {}
    consumed: Set[Future] = set()
    shutdown_completed = False

    def consume(future: Future) -> None:
        """Mark ``future`` as fully handled by this loop.

        Called only *after* its result was recorded (or found to have
        nothing to record), so an interruption between a future finishing
        and its result being persisted cannot lose that result: the drain
        below re-reads anything not marked yet.
        """
        consumed.add(future)

    try:
        try:
            for index, work in enumerate(work_items):
                # Submit and register as one deferral unit: the parked signal
                # is raised only once the future is in the mapping, so the
                # drain below sees every future handed to the executor.
                with scope.defer_signals():
                    future_to_index[executor.submit(execute_with_index, (index, work))] = index

            for future in as_completed(future_to_index):
                index = future_to_index[future]
                try:
                    index, result = future.result()
                except OperationCancelled as exc:
                    # Two sources raise OperationCancelled at this call.  The
                    # work item's own cancellation travels inside the future,
                    # so ``future.result()`` re-raises that exact object: a
                    # per-future outcome — consume it and keep draining.  A
                    # real SIGTERM raises a fresh exception on this thread
                    # that the future never saw; consuming it would swallow
                    # the interruption (and lose the completed result it
                    # interrupted).  Re-raise so the handler below keeps the
                    # finished results and exits with the signal's code.
                    if future.done() and not future.cancelled() and future.exception() is exc:
                        consume(future)
                        continue
                    raise
                except CancelledError:
                    # The work item was cancelled before it started.
                    consume(future)
                    continue
                except Exception as exc:  # noqa: BLE001
                    # Per-future exception handling: convert unexpected errors into a
                    # failed TestResult envelope so the parallel batch does not abort
                    # and earlier completed futures can still be persisted.
                    test_case, _trial_num = work_items[index]
                    result = _failed_result_envelope(runner, test_case, _trial_num, trials, exc)

                if result is None:
                    # Skipped because the run was cancelled before it started.
                    consume(future)
                    continue

                # Persist and acknowledge as one unit: a signal landing inside
                # this block is deferred until both ran, so the interruption
                # drain can never re-record a result whose persistence was
                # interrupted by a signal.
                with scope.defer_signals():
                    record_result(index, result)
                    consume(future)
        except (KeyboardInterrupt, OperationCancelled):
            # The run was interrupted.  Stop the queued work items, keep the
            # results that finished before the interruption, and let the
            # executor shut down so the running cages finish their teardown.
            # Repeated signals are absorbed for the grace window so a second
            # SIGINT/SIGTERM cannot abort the cleanup halfway or change the
            # first signal's exit code; after the window — or on a repeat of
            # the repeat — they force-escape a wait that will not finish
            # instead of being swallowed forever.
            with scope.suppress_signal_exceptions(grace_seconds=_CLEANUP_SIGNAL_GRACE_SECONDS):
                scope.cancel("interrupted")
                try:
                    executor.shutdown(wait=True, cancel_futures=True)
                    shutdown_completed = True
                finally:
                    # Persist what finished before the interruption — also
                    # when the wait above was force-escaped: the drain only
                    # reads already-finished futures, so it never blocks.
                    _drain_finished_futures(future_to_index, consumed, record_result, work_items, runner, trials)
            raise
    finally:
        if not shutdown_completed:
            # Normal completion: every work item was consumed, so joining the
            # idle workers is immediate.  A force escape must not block again
            # here — that would recreate the unbounded, unsuppressed wait the
            # escape just left — so it hands the executor a non-blocking
            # shutdown instead; interpreter exit joins any still-running
            # worker (a worker stuck in an uninterruptible call still delays
            # exit — Python cannot kill threads, and this does not pretend
            # otherwise).
            force_escaped = isinstance(sys.exc_info()[1], (KeyboardInterrupt, OperationCancelled))
            executor.shutdown(wait=not force_escaped, cancel_futures=True)

    final_results: List[TestResult] = [r for r in parallel_results if r is not None]
    return final_results


def _failed_result_envelope(runner: Any, test_case: Any, trial_num: int, trials: int, exc: BaseException) -> TestResult:
    """Build the failed ``TestResult`` envelope for a work item that raised.

    Used by the completion loop and by the interruption drain so a work item
    that failed with an unexpected error is persisted the same way on both
    paths.
    """
    origin = self_safe_origin(runner)
    result = TestResult(
        framework=getattr(origin, "framework", ""),
        category=getattr(origin, "category", ""),
        test_case=test_case,
        mut_model="",
        judge_model="",
    )
    result.error = f"parallel_executor_exception: {exc}"
    result.passed = False
    result.trial = trial_num + 1
    result.trials_total = trials
    return result


def _drain_finished_futures(
    future_to_index: Dict[Future, int],
    consumed: Set[Future],
    record_result: Callable[[int, TestResult], None],
    work_items: List[Tuple[Any, int]],
    runner: Any,
    trials: int,
) -> None:
    """Persist the results of futures that finished before the interruption.

    Only already-finished futures are read, so this never blocks on a worker
    that is still tearing down.  Futures the completion loop already handled
    are skipped; anything else — including a work item that failed with an
    unexpected error — is recorded here instead of being dropped.
    """
    for future, index in future_to_index.items():
        if future in consumed or not future.done():
            continue
        if future.cancelled():
            continue
        try:
            _index, result = future.result()
        except OperationCancelled:
            continue
        except CancelledError:
            # A cancelled future carries no result to keep.
            continue
        except Exception as exc:  # noqa: BLE001 - mirror the completion loop's envelope
            test_case, trial_num = work_items[index]
            result = _failed_result_envelope(runner, test_case, trial_num, trials, exc)
        if result is None:
            continue
        record_result(index, result)


def self_safe_origin(runner: Any) -> Any:
    """Return the underlying origin (e.g., ``LiveTestRunner``) for safe attribute access.

    Used by the parallel exception handler to recover the framework/category
    fields when synthesising a failed ``TestResult`` from a worker exception.
    """
    origin = getattr(runner, "_original", None)
    if origin is not None:
        return origin
    return runner


def _is_harness_blocking_failure(result: TestResult) -> bool:
    """Return True only for failures that should halt the remaining trial set.

    Blocking failures are early-stage bootstrap/config errors that would
    invalidate every subsequent trial (e.g., workspace setup failure).
    Non-blocking include agent execution errors, network issues, and
    model protocol failures — these are allowed to complete for stability analysis.
    """
    if not result.error:
        return False

    judge_output = result.judge_output or {}
    failure_class = judge_output.get("failure_class")
    first_failed_stage = judge_output.get("first_failed_stage")

    if failure_class in {"agent_execution", "network_connectivity", "model_protocol_compatibility"}:
        return False

    return first_failed_stage in {"config_resolution", "workspace_setup", "environment_bootstrap"}
