"""Unit tests for the cooperative cancellation primitives."""

from __future__ import annotations

import os
import signal
import threading
import time

import pytest

from nichebench.execution import cancellation
from nichebench.execution.cancellation import (
    CancellationScope,
    CancellationToken,
    OperationCancelled,
    exit_code_for_cancellation,
)


class TestCancellationToken:
    def test_token_starts_uncancelled(self):
        token = CancellationToken()
        assert token.cancelled is False
        assert token.reason == ""

    def test_cancel_sets_flag_and_reason(self):
        token = CancellationToken()
        token.cancel("SIGINT")
        assert token.cancelled is True
        assert token.reason == "SIGINT"

    def test_cancel_keeps_the_first_reason(self):
        token = CancellationToken()
        token.cancel("first")
        token.cancel("second")
        assert token.reason == "first"

    def test_raise_if_cancelled_is_a_noop_while_running(self):
        token = CancellationToken()
        token.raise_if_cancelled()

    def test_raise_if_cancelled_raises_operation_cancelled(self):
        token = CancellationToken()
        token.cancel("stop")
        with pytest.raises(OperationCancelled) as excinfo:
            token.raise_if_cancelled()
        assert excinfo.value.reason == "stop"

    def test_operation_cancelled_is_not_an_exception_subclass(self):
        # ``except Exception`` handlers (per-future error envelopes, judge
        # fallbacks) must not be able to swallow a cancellation.
        assert not issubclass(OperationCancelled, Exception)

    def test_wait_returns_true_once_cancelled(self):
        token = CancellationToken()
        threading.Timer(0.05, token.cancel).start()
        assert token.wait(timeout=5) is True

    def test_wait_times_out_while_running(self):
        token = CancellationToken()
        assert token.wait(timeout=0.05) is False


class TestCancellationScope:
    def test_registered_callback_runs_on_cancel(self):
        scope = CancellationScope()
        calls: list[str] = []
        scope.register(lambda: calls.append("called"))
        scope.cancel("stop")
        assert calls == ["called"]
        assert scope.token.cancelled

    def test_unregistered_callback_does_not_run(self):
        scope = CancellationScope()
        calls: list[str] = []
        callback = lambda: calls.append("called")  # noqa: E731
        scope.register(callback)
        scope.unregister(callback)
        scope.cancel("stop")
        assert calls == []

    def test_failing_callback_does_not_break_the_cancellation(self):
        scope = CancellationScope()
        calls: list[str] = []

        def boom() -> None:
            raise RuntimeError("boom")

        scope.register(boom)
        scope.register(lambda: calls.append("called"))
        scope.cancel("stop")
        assert scope.token.cancelled
        assert calls == ["called"]

    def test_register_after_cancel_runs_the_callback_immediately(self):
        # A cage that registers while the run is already cancelled must still
        # get its teardown callback instead of queueing it forever.
        scope = CancellationScope()
        scope.cancel("stop")
        calls: list[str] = []
        scope.register(lambda: calls.append("called"))
        assert calls == ["called"]

    def test_a_callback_registered_after_cancel_runs_only_once(self):
        scope = CancellationScope()
        scope.cancel("stop")
        calls: list[str] = []

        def callback() -> None:
            calls.append("called")

        scope.register(callback)
        scope.register(callback)
        scope.cancel("stop again")
        assert calls == ["called"]

    def test_cancel_notifies_each_callback_once(self):
        scope = CancellationScope()
        calls: list[str] = []
        scope.register(lambda: calls.append("called"))
        scope.cancel("stop")
        scope.cancel("stop again")
        assert calls == ["called"]

    def test_register_from_another_thread_is_safe_while_cancelling(self):
        scope = CancellationScope()
        calls: list[str] = []
        started = threading.Event()
        release = threading.Event()

        def slow_callback() -> None:
            started.set()
            release.wait(5)

        scope.register(slow_callback)

        canceller = threading.Thread(target=scope.cancel, args=("stop",))
        canceller.start()
        assert started.wait(5)

        # Registering while the cancellation is notifying must not deadlock
        # and must run the new callback.
        other = threading.Thread(target=scope.register, args=(lambda: calls.append("late"),))
        other.start()
        other.join(5)
        release.set()
        canceller.join(5)
        assert not other.is_alive()
        assert not canceller.is_alive()
        assert calls == ["late"]

    def test_scope_is_usable_as_a_context_manager(self):
        scope = CancellationScope()
        with scope as entered:
            assert entered is scope


class TestSignalHandlers:
    def test_sigint_cancels_the_scope_and_raises_keyboard_interrupt(self):
        scope = CancellationScope()
        previous = signal.getsignal(signal.SIGINT)
        try:
            scope.install_signal_handlers()
            with pytest.raises(KeyboardInterrupt):
                os.kill(os.getpid(), signal.SIGINT)
            assert scope.token.cancelled
            assert scope.token.reason == "SIGINT"
        finally:
            scope.restore_signal_handlers()
        assert signal.getsignal(signal.SIGINT) is previous

    def test_sigterm_cancels_the_scope_and_raises_operation_cancelled(self):
        scope = CancellationScope()
        previous = signal.getsignal(signal.SIGTERM)
        try:
            scope.install_signal_handlers()
            with pytest.raises(OperationCancelled):
                os.kill(os.getpid(), signal.SIGTERM)
            assert scope.token.cancelled
            assert scope.token.reason == "SIGTERM"
        finally:
            scope.restore_signal_handlers()
        assert signal.getsignal(signal.SIGTERM) is previous

    def test_handlers_are_restored_after_the_scope_closes(self):
        previous_int = signal.getsignal(signal.SIGINT)
        previous_term = signal.getsignal(signal.SIGTERM)
        with CancellationScope():
            assert signal.getsignal(signal.SIGINT) is not previous_int
            assert signal.getsignal(signal.SIGTERM) is not previous_term
        assert signal.getsignal(signal.SIGINT) is previous_int
        assert signal.getsignal(signal.SIGTERM) is previous_term

    def test_install_is_a_noop_outside_the_main_thread(self):
        scope = CancellationScope()
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                scope.install_signal_handlers()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        assert errors == []


class TestSignalDeferral:
    """Deferral regions park signal exceptions until they exit."""

    def test_the_token_is_cancelled_immediately_but_the_region_finishes(self):
        scope = CancellationScope()
        steps: list[str] = []
        # The parked exception surfaces when the deferral region exits, i.e.
        # while ``pytest.raises`` is still active inside the scope.
        with scope, pytest.raises(KeyboardInterrupt), scope.defer_signals():
            os.kill(os.getpid(), signal.SIGINT)
            # The handler cancelled the scope right away, yet no
            # exception surfaced inside the region.
            assert scope.token.cancelled
            assert scope.token.reason == "SIGINT"
            steps.append("body")
        assert steps == ["body"]

    def test_repeated_signals_keep_only_the_first_parked_exception(self):
        scope = CancellationScope()
        steps: list[str] = []
        with scope, pytest.raises(KeyboardInterrupt), scope.defer_signals():
            os.kill(os.getpid(), signal.SIGINT)
            # Neither a repeat of the first signal nor a different
            # signal raises inside the region: only the first
            # exception is parked.
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGTERM)
            steps.append("body")
        assert steps == ["body"]
        assert scope.token.reason == "SIGINT"

    def test_suppressed_region_drops_the_parked_signal(self):
        scope = CancellationScope()
        steps: list[str] = []
        with scope:
            with scope.suppress_signal_exceptions():
                os.kill(os.getpid(), signal.SIGINT)
                steps.append("cleanup")
            steps.append("after")
            # The deferral state was reset: signals raise immediately again.
            with pytest.raises(KeyboardInterrupt):
                os.kill(os.getpid(), signal.SIGINT)
        assert steps == ["cleanup", "after"]

    def test_a_failing_region_keeps_its_own_exception(self):
        scope = CancellationScope()
        with scope, pytest.raises(ValueError, match="callback exploded"), scope.defer_signals():
            os.kill(os.getpid(), signal.SIGINT)
            raise ValueError("callback exploded")
        # The cancellation itself was still recorded.
        assert scope.token.cancelled


class TestGraceBoundedSuppression:
    """A suppress region opened with ``grace_seconds`` stays force-escapable.

    Without a grace window a suppression region absorbs *every* repeated
    signal, so a cleanup blocked on an uninterruptible call traps the user
    forever.  With one, the first extra signal inside the window is still
    absorbed (cleanup finishes, the first signal keeps the exit code), but a
    repeat of that repeat — or any extra signal once the window has elapsed —
    raises instead of being swallowed.
    """

    def test_the_first_extra_signal_inside_the_window_is_absorbed(self):
        scope = CancellationScope()
        steps: list[str] = []
        with scope:
            with scope.suppress_signal_exceptions(grace_seconds=30.0):
                os.kill(os.getpid(), signal.SIGINT)
                # The token was cancelled immediately, but no exception
                # surfaced inside the region.
                assert scope.token.cancelled
                steps.append("cleanup")
            steps.append("after")
            # The region completed and dropped the parked signal: the
            # deferral state was reset, so signals raise immediately again.
            with pytest.raises(KeyboardInterrupt):
                os.kill(os.getpid(), signal.SIGINT)
        assert steps == ["cleanup", "after"]
        assert scope.token.reason == "SIGINT"

    def test_a_repeat_of_the_extra_signal_force_escapes_the_window(self):
        scope = CancellationScope()
        steps: list[str] = []
        with scope, pytest.raises(KeyboardInterrupt), scope.suppress_signal_exceptions(grace_seconds=30.0):
            os.kill(os.getpid(), signal.SIGINT)  # absorbed: first extra
            steps.append("cleanup")
            os.kill(os.getpid(), signal.SIGINT)  # explicit repeat: escape
            steps.append("unreachable")
        # The token was still cancelled by both signals.
        assert steps == ["cleanup"]
        assert scope.token.cancelled

    def test_a_signal_after_the_window_force_escapes(self):
        scope = CancellationScope()
        steps: list[str] = []
        with scope, pytest.raises(KeyboardInterrupt), scope.suppress_signal_exceptions(grace_seconds=0.0):
            time.sleep(0.01)  # let the zero-length window elapse
            os.kill(os.getpid(), signal.SIGINT)
            steps.append("unreachable")
        assert steps == []
        assert scope.token.cancelled

    def test_a_sigterm_escape_keeps_its_operation_cancelled_type(self):
        # The escape must stay signal-correct: SIGTERM still surfaces as
        # ``OperationCancelled`` (exit code 143), never as a KeyboardInterrupt.
        scope = CancellationScope()
        with scope, pytest.raises(OperationCancelled) as caught, scope.suppress_signal_exceptions(grace_seconds=0.0):
            time.sleep(0.01)
            os.kill(os.getpid(), signal.SIGTERM)
        assert caught.value.reason == "SIGTERM"

    def test_the_window_state_resets_when_the_region_exits(self):
        # A second grace region must start a fresh window: its first extra
        # signal is absorbed again instead of inheriting the previous
        # region's extra count (which would escape immediately).
        scope = CancellationScope()
        steps: list[str] = []
        with scope:
            with scope.suppress_signal_exceptions(grace_seconds=30.0):
                os.kill(os.getpid(), signal.SIGINT)
                steps.append("first")
            with scope.suppress_signal_exceptions(grace_seconds=30.0):
                os.kill(os.getpid(), signal.SIGINT)
                steps.append("second")
        assert steps == ["first", "second"]

    def test_without_a_grace_window_repeated_signals_stay_absorbed(self):
        # Explicit regression guard for the default: callers that do not opt
        # in (runtime finaliser, cage teardown) keep absolute suppression.
        scope = CancellationScope()
        steps: list[str] = []
        with scope, scope.suppress_signal_exceptions():
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGTERM)
            steps.append("cleanup")
        assert steps == ["cleanup"]
        assert scope.token.reason == "SIGINT"


class TestThreadLocalScope:
    def test_scope_binding_round_trip(self):
        scope = CancellationScope()
        assert cancellation.current_scope() is None
        assert cancellation.current_token() is None
        cancellation.set_current_scope(scope)
        try:
            assert cancellation.current_scope() is scope
            assert cancellation.current_token() is scope.token
        finally:
            cancellation.clear_current_scope()
        assert cancellation.current_scope() is None
        assert cancellation.current_token() is None

    def test_binding_is_thread_local(self):
        scope = CancellationScope()
        observed: list[object] = []

        def worker() -> None:
            observed.append(cancellation.current_scope())

        cancellation.set_current_scope(scope)
        try:
            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()
        finally:
            cancellation.clear_current_scope()
        assert observed == [None]


class TestExitCodes:
    def test_keyboard_interrupt_maps_to_130(self):
        assert exit_code_for_cancellation(KeyboardInterrupt()) == 130

    def test_operation_cancelled_maps_to_143(self):
        assert exit_code_for_cancellation(OperationCancelled("SIGTERM")) == 143
