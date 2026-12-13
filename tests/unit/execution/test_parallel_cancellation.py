"""Unit tests for the cancellation behaviour of the parallel executor."""

from __future__ import annotations

import signal
import threading
import time
from types import SimpleNamespace
from typing import Any, List

import pytest

from nichebench.execution import cancellation
from nichebench.execution.cancellation import CancellationScope, OperationCancelled
from nichebench.execution.parallel import execute_tests_parallel


def _case(case_id: str) -> Any:
    return SimpleNamespace(id=case_id)


def _result(case: Any) -> Any:
    from nichebench.execution.result import TestResult

    return TestResult("framework", "runtime", case, "mut/model", "judge/model")


class TestQueuedWorkItemsDoNotStart:
    def test_queued_task_is_never_executed_after_cancellation(self):
        cases = [_case("canceller"), _case("busy"), _case("queued")]
        called: List[str] = []
        busy_started = threading.Event()

        def fake_task(test_case, runner=None, trial=0):
            called.append(test_case.id)
            scope = cancellation.current_scope()
            assert scope is not None
            if test_case.id == "busy":
                busy_started.set()
                while not scope.token.cancelled:
                    time.sleep(0.01)
                return _result(test_case)
            if test_case.id == "canceller":
                assert busy_started.wait(timeout=10)
                scope.cancel("test-cancellation")
                return _result(test_case)
            return _result(test_case)

        results = execute_tests_parallel(cases, fake_task, parallelism=2)

        # The third work item is picked up only after a worker freed up, which
        # happens after the cancellation: it must return without running.
        assert "queued" not in called
        assert all(result.test_case.id != "queued" for result in results)

    def test_outcomes_produced_after_the_cancellation_are_dropped(self):
        cases = [_case("canceller"), _case("late_result"), _case("late_error")]
        saved: List[Any] = []
        barrier = threading.Barrier(3)

        def fake_task(test_case, runner=None, trial=0):
            barrier.wait(timeout=10)
            scope = cancellation.current_scope()
            assert scope is not None
            if test_case.id == "canceller":
                scope.cancel("test-cancellation")
                # Its own outcome also postdates the cancellation.
                return _result(test_case)
            while not scope.token.cancelled:
                time.sleep(0.01)
            if test_case.id == "late_error":
                # An ordinary error caused by the interruption itself must
                # not become a scored failure row.
                raise RuntimeError("teardown exploded")
            return _result(test_case)

        results = execute_tests_parallel(
            cases,
            fake_task,
            parallelism=3,
            save_callback=saved.append,
        )

        # Neither the late results nor the interruption-induced error is
        # persisted, and the error does not abort the batch either.
        assert results == []
        assert saved == []

    def test_a_result_completed_before_the_cancellation_is_kept(self):
        cases = [_case("quick"), _case("late")]
        saved: List[Any] = []
        quick_saved = threading.Event()

        def save(result: Any) -> None:
            saved.append(result)
            if result.test_case.id == "quick":
                quick_saved.set()

        def fake_task(test_case, runner=None, trial=0):
            if test_case.id == "late":
                # Cancel only once the other result was fully persisted, so
                # the completed future predates the cancellation.
                assert quick_saved.wait(timeout=10)
                scope = cancellation.current_scope()
                assert scope is not None
                scope.cancel("test-cancellation")
                # Produced after the cancellation: dropped at the boundary.
                return _result(test_case)
            return _result(test_case)

        results = execute_tests_parallel(
            cases,
            fake_task,
            parallelism=2,
            save_callback=save,
        )

        assert [result.test_case.id for result in results] == ["quick"]
        assert [result.test_case.id for result in saved] == ["quick"]


class TestSequentialPath:
    def test_sequential_path_stops_before_the_next_task(self):
        cases = [_case("first"), _case("second")]
        called: List[str] = []

        def fake_task(test_case, runner=None, trial=0):
            called.append(test_case.id)
            scope = cancellation.current_scope()
            scope.cancel("test-cancellation")
            return _result(test_case)

        with pytest.raises(OperationCancelled):
            execute_tests_parallel(cases, fake_task, parallelism=1)

        assert called == ["first"]

    def test_sequential_path_binds_the_scope_to_the_thread(self):
        seen: List[Any] = []

        def fake_task(test_case, runner=None, trial=0):
            seen.append(cancellation.current_scope())
            return _result(test_case)

        execute_tests_parallel([_case("only")], fake_task, parallelism=1)

        assert len(seen) == 1
        assert seen[0] is not None
        # The binding is cleared once the work item is done.
        assert cancellation.current_scope() is None


class TestWorkItemCancellationIsAnOutcome:
    def test_a_work_item_operation_cancelled_is_consumed_not_propagated(self):
        """A work item's own cancellation travels inside its future.

        ``future.result()`` re-raises that exact object, which the completion
        loop recognises as a per-future outcome.  Only a signal-raised
        ``OperationCancelled`` — a fresh exception the future never saw — is
        the run's interruption.
        """
        cases = [_case("canceller"), _case("normal")]

        def fake_task(test_case, runner=None, trial=0):
            if test_case.id == "canceller":
                raise OperationCancelled("item-cancelled")
            return _result(test_case)

        results = execute_tests_parallel(cases, fake_task, parallelism=2)

        assert [result.test_case.id for result in results] == ["normal"]


class TestScopeLifecycle:
    def test_scope_is_bound_inside_worker_threads(self):
        seen: List[Any] = []

        def fake_task(test_case, runner=None, trial=0):
            seen.append(cancellation.current_scope())
            return _result(test_case)

        execute_tests_parallel([_case("only")], fake_task, parallelism=2)

        assert len(seen) == 1
        assert seen[0] is not None
        assert seen[0].token.cancelled is False

    def test_signal_handlers_are_restored_after_the_run(self):
        previous_int = signal.getsignal(signal.SIGINT)
        previous_term = signal.getsignal(signal.SIGTERM)

        execute_tests_parallel([], lambda *args, **kwargs: None, parallelism=2)

        assert signal.getsignal(signal.SIGINT) is previous_int
        assert signal.getsignal(signal.SIGTERM) is previous_term

    def test_scope_is_not_left_behind_on_the_worker_thread(self):
        def fake_task(test_case, runner=None, trial=0):
            return _result(test_case)

        execute_tests_parallel([_case("only")], fake_task, parallelism=2)
        assert cancellation.current_scope() is None


class TestScopeUnit:
    def test_scope_cancel_invokes_registered_callbacks(self):
        scope = CancellationScope()
        calls: List[str] = []
        scope.register(lambda: calls.append("called"))
        scope.cancel("stop")
        assert calls == ["called"]
        assert scope.token.cancelled


class TestInterruptionKeepsFinishedResults:
    """An interrupt between a future finishing and its record must not lose it."""

    @staticmethod
    def _flaky_saver(saved: List[Any]) -> Any:
        """``save_callback`` that interrupts on its second invocation only.

        The first record completes — which means both work items finished
        (and passed the worker-boundary token check) before the interruption
        — and the interrupt lands inside the second record: that record must
        be finished by the drain instead of being lost.
        """
        attempts = {"count": 0}

        def save(result: Any) -> None:
            attempts["count"] += 1
            if attempts["count"] == 2:
                # The interruption lands while this result is being recorded:
                # the result must still be persisted by the drain.
                raise KeyboardInterrupt()
            saved.append(result)

        return save

    def test_a_result_recorded_during_the_interrupt_is_still_persisted(self):
        cases = [_case("first"), _case("second")]
        saved: List[Any] = []
        second_done = threading.Event()

        def fake_task(test_case, runner=None, trial=0):
            if test_case.id == "first":
                # Finish only once the other work item is done, so both are
                # running — and therefore never cancelled — when the interrupt
                # lands in the first record.
                assert second_done.wait(timeout=10)
            else:
                second_done.set()
            return _result(test_case)

        with pytest.raises(KeyboardInterrupt):
            execute_tests_parallel(
                cases,
                fake_task,
                parallelism=2,
                save_callback=self._flaky_saver(saved),
            )

        assert {result.test_case.id for result in saved} == {"first", "second"}

    def test_a_failed_work_item_is_still_persisted_during_the_interrupt(self):
        cases = [_case("fails"), _case("fast")]
        saved: List[Any] = []
        started = threading.Event()

        def fake_task(test_case, runner=None, trial=0):
            if test_case.id == "fails":
                started.set()
                time.sleep(0.3)
                raise RuntimeError("worker exploded")
            # Finish only once the failing work item is running, so it can
            # never be cancelled out of the queue by the interruption.
            assert started.wait(timeout=10)
            return _result(test_case)

        with pytest.raises(KeyboardInterrupt):
            execute_tests_parallel(
                cases,
                fake_task,
                parallelism=2,
                save_callback=self._flaky_saver(saved),
            )

        by_id = {result.test_case.id: result for result in saved}
        assert set(by_id) == {"fails", "fast"}
        # The failed work item keeps the same envelope it would have had
        # without an interruption.
        assert by_id["fails"].passed is False
        assert "parallel_executor_exception" in by_id["fails"].error
