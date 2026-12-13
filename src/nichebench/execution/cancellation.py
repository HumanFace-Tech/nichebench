"""Cooperative cancellation for benchmark execution.

**Ownership**: This module owns the cancellation token, the per-run
cancellation scope (token + cancel callbacks + signal handlers), and the
thread-local binding that lets a worker thread reach the scope of the run it
belongs to.

**Design constraints**:
- Cancellation is *cooperative*: a worker stops when it observes the token.
  Nothing is killed from the outside, so the existing teardown paths (cage
  container removal, DDEV project delete, capture finalisation) always run.
- No process-global state: the scope is created per execution, the signal
  handlers are restored when the run ends, and the thread-local binding is
  cleared when a work item finishes.
- ``OperationCancelled`` derives from ``BaseException`` so ordinary
  ``except Exception`` handlers (per-future error envelopes, judge
  fallbacks) cannot turn a cancellation into a scored failure.

**Signal contract**:
- ``SIGINT`` cancels the scope and then raises ``KeyboardInterrupt`` in the
  main thread, matching the default interpreter behaviour while adding the
  cooperative stop.
- ``SIGTERM`` cancels the scope and then raises ``OperationCancelled`` in the
  main thread.  Without this, ``SIGTERM`` killed the process outright and
  skipped every teardown step.
- Inside a deferral region (``defer_signals`` / ``suppress_signal_exceptions``)
  the handlers still cancel the scope immediately but park their exception
  instead of raising it: the region finishes its work — a persistence unit or
  the interruption drain — and the parked exception is raised (or dropped, for
  cleanup) when the outermost region exits.
- A suppress region opened with ``grace_seconds`` stays *escapable*: the first
  extra signal inside the grace window is still absorbed (so teardown and the
  result drain finish and the first signal keeps the exit code), but a repeat
  of that repeat — or any extra signal once the window has elapsed — raises
  immediately instead of being swallowed.  This bounds how long a cleanup
  blocked on an uninterruptible call can trap the user.  Honest limitation:
  the escape frees the *main thread's* wait only; Python cannot kill worker
  threads, so a worker stuck in an uninterruptible call still delays
  interpreter exit (which joins executor threads at shutdown).
"""

from __future__ import annotations

import contextlib
import signal
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional

__all__ = [
    "CancellationScope",
    "CancellationToken",
    "OperationCancelled",
    "clear_current_scope",
    "current_scope",
    "current_token",
    "exit_code_for_cancellation",
    "set_current_scope",
]


class OperationCancelled(BaseException):
    """Raised in a worker thread when the run was cancelled.

    Derives from ``BaseException`` on purpose: a cancellation is not a test
    failure, so it must not be swallowed by the ``except Exception`` handlers
    that turn worker errors into scored result rows.
    """

    def __init__(self, reason: str = "cancelled") -> None:
        super().__init__(reason)
        self.reason = reason
        # Optional partial output of the cancelled command.  The cage path
        # fills these in so the interrupted run still gets a run log.
        self.partial_stdout: str = ""
        self.partial_stderr: str = ""


class CancellationToken:
    """Thread-safe cancellation flag shared by the main thread and workers."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._reason = ""
        # Reentrant: the signal handler runs on the main thread and may
        # re-enter ``cancel``/``reason`` while the main thread already holds
        # the lock.
        self._lock = threading.RLock()

    def cancel(self, reason: str = "cancelled") -> None:
        """Request cancellation.  Only the first reason is kept."""
        with self._lock:
            if self._event.is_set():
                return
            self._reason = reason
        self._event.set()

    @property
    def cancelled(self) -> bool:
        """Return True once :meth:`cancel` was called."""
        return self._event.is_set()

    @property
    def reason(self) -> str:
        """Return the cancellation reason (empty while not cancelled)."""
        with self._lock:
            return self._reason

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Block until cancelled or ``timeout`` seconds elapsed."""
        return self._event.wait(timeout)

    def raise_if_cancelled(self) -> None:
        """Raise :class:`OperationCancelled` when the token is cancelled."""
        if self._event.is_set():
            raise OperationCancelled(self.reason)


class CancellationScope:
    """Per-run cancellation scope.

    Owns the token, the cancel callbacks (registered by running cages so a
    cancellation can stop their child process immediately), and the optional
    ``SIGINT``/``SIGTERM`` handlers.
    """

    def __init__(self) -> None:
        self.token = CancellationToken()
        self._callbacks: List[Callable[[], None]] = []
        # Callbacks already handed to their owner.  Kept so a callback fires
        # exactly once, whatever order ``register``/``cancel`` race in.
        self._invoked: List[Callable[[], None]] = []
        # Reentrant for the same reason as the token's lock: the signal
        # handler runs on the main thread and can interrupt this thread while
        # it already holds the lock.
        self._lock = threading.RLock()
        self._previous_handlers: Dict[int, Any] = {}
        # Signal deferral state: while a deferral region runs the handlers
        # park their exception here instead of raising it (see
        # ``_deferred_signals``).  Only the main thread enters regions and
        # only the main thread receives signals, but the lock still guards
        # the state against ``cancel``/``register`` running on workers.
        self._defer_depth = 0
        self._deferred_exc: Optional[BaseException] = None
        self._defer_suppress = False
        # Grace-window state of the outermost suppress region opened with
        # ``grace_seconds`` (None outside such a region).  Guarded by the
        # same reentrant lock as the deferral counters.
        self._suppress_grace: Optional[float] = None
        self._suppress_started: Optional[float] = None
        self._suppress_extras = 0

    # -- cancel callbacks ------------------------------------------------

    def register(self, callback: Callable[[], None]) -> None:
        """Register a callback invoked once when the scope is cancelled.

        Registering *after* the scope was already cancelled runs the callback
        immediately instead of queueing it forever, so a cage that starts (or
        re-registers) during a cancellation still stops its child.  The
        invocation is deduplicated: a callback never runs twice, including
        when the cancellation itself interrupts this thread mid-registration.
        """
        with self._lock:
            if callback in self._callbacks or callback in self._invoked:
                return
            self._callbacks.append(callback)
            if not self.token.cancelled:
                return
        # The scope was already cancelled (or was cancelled while the line
        # above ran): take the callback out of the queue and run it now.
        self._invoke(callback)

    def unregister(self, callback: Callable[[], None]) -> None:
        """Remove a previously registered cancel callback."""
        with self._lock, contextlib.suppress(ValueError):
            self._callbacks.remove(callback)

    def cancel(self, reason: str = "cancelled") -> None:
        """Cancel the scope and notify every registered callback once."""
        self.token.cancel(reason)
        with self._lock:
            callbacks = list(self._callbacks)
        for callback in callbacks:
            self._invoke(callback)

    def _invoke(self, callback: Callable[[], None]) -> None:
        """Run ``callback`` at most once, outside the lock."""
        with self._lock:
            if callback in self._invoked:
                return
            self._invoked.append(callback)
            with contextlib.suppress(ValueError):
                self._callbacks.remove(callback)
        # A callback must never break the cancellation itself.
        with contextlib.suppress(Exception):
            callback()

    # -- signal handling -------------------------------------------------

    def install_signal_handlers(self) -> None:
        """Install cooperative ``SIGINT``/``SIGTERM`` handlers.

        A no-op outside the main thread: ``signal.signal`` is only legal on
        the main thread, and only the main thread receives signals.
        """
        if threading.current_thread() is not threading.main_thread():
            return
        for signum in (signal.SIGINT, signal.SIGTERM):
            if signum in self._previous_handlers:
                continue
            try:
                previous = signal.getsignal(signum)
                signal.signal(signum, self._make_handler(signum))
            except (ValueError, OSError, RuntimeError):
                continue
            self._previous_handlers[signum] = previous

    def restore_signal_handlers(self) -> None:
        """Restore the signal handlers that were installed before the run."""
        for signum, previous in list(self._previous_handlers.items()):
            with contextlib.suppress(ValueError, OSError, TypeError, RuntimeError):
                signal.signal(signum, previous)
        self._previous_handlers.clear()

    def _make_handler(self, signum: int) -> Callable[[int, Any], None]:
        def _handle(received_signum: int, _frame: Any) -> None:
            reason = "SIGINT" if received_signum == signal.SIGINT else "SIGTERM"
            self.cancel(reason)
            if received_signum == signal.SIGINT:
                interruption: BaseException = KeyboardInterrupt(f"Run cancelled by {reason}")
            else:
                interruption = OperationCancelled(reason)
            with self._lock:
                if self._defer_depth > 0:
                    escape = False
                    if self._suppress_grace is not None and self._suppress_started is not None:
                        # Grace-bounded suppression: the first extra signal
                        # inside the window is absorbed so the cleanup can
                        # finish and the first signal keeps the exit code.
                        # A repeat of that repeat — or any extra signal once
                        # the window has elapsed — escapes instead, so a
                        # cleanup blocked on an uninterruptible call cannot
                        # trap the user forever.
                        self._suppress_extras += 1
                        escape = self._suppress_extras > 1 or (
                            time.monotonic() - self._suppress_started > self._suppress_grace
                        )
                    if escape:
                        raise interruption
                    # Inside a deferral region: the token is already cancelled
                    # (the "immediate signal"), so park the exception and let
                    # the region finish its work.  A repeated signal does not
                    # replace the parked exception.
                    if self._deferred_exc is None:
                        self._deferred_exc = interruption
                    return
            raise interruption

        return _handle

    # -- signal deferral --------------------------------------------------

    def defer_signals(self) -> contextlib.AbstractContextManager[None]:
        """Defer signal exceptions raised inside the block until it exits.

        The handlers still cancel the scope immediately — token plus cancel
        callbacks — but the exception they would raise is parked instead of
        unwinding the block, so a persistence unit (append, incremental save,
        summary) always completes before the interruption surfaces.  On exit
        from the outermost region the parked exception is raised; repeated
        signals park only the first one.

        Only signal-delivered exceptions are deferred.  A callback raising on
        its own still interrupts the block, and no exactly-once guarantee is
        made for that case (nor for signals the OS cannot deliver, e.g.
        ``SIGKILL``).
        """
        return self._deferred_signals(suppress=False)

    def suppress_signal_exceptions(
        self, *, grace_seconds: Optional[float] = None
    ) -> contextlib.AbstractContextManager[None]:
        """Park signal exceptions while the block runs and drop them on exit.

        Used for cleanup and the interruption drain: a second ``SIGINT``/
        ``SIGTERM`` still cancels the scope (idempotently) but must not abort
        the teardown or the persistence of results that finished before the
        interruption.

        ``grace_seconds`` makes the suppression *bounded* instead of absolute:

        * within the window the first extra signal is absorbed exactly as
          without a grace (teardown finishes, the first signal keeps the
          exit code);
        * a repeat of that extra signal, or any extra signal once the window
          has elapsed, raises immediately — a force escape from a cleanup
          that is blocked on an uninterruptible call.

        The escape only abandons the main thread's wait.  Worker threads
        cannot be killed from Python, so a worker stuck in an uninterruptible
        call still delays interpreter exit; the escape does not pretend
        otherwise.
        """
        return self._deferred_signals(suppress=True, grace_seconds=grace_seconds)

    @contextlib.contextmanager
    def _deferred_signals(self, *, suppress: bool, grace_seconds: Optional[float] = None) -> Iterator[None]:
        """Shared implementation of the two deferral regions above."""
        with self._lock:
            self._defer_depth += 1
            if self._defer_depth == 1:
                self._deferred_exc = None
                self._defer_suppress = suppress
                if suppress and grace_seconds is not None:
                    self._suppress_grace = grace_seconds
                    self._suppress_started = time.monotonic()
                    self._suppress_extras = 0
        body_failed = False
        try:
            yield
        except BaseException:
            body_failed = True
            raise
        finally:
            with self._lock:
                self._defer_depth -= 1
                parked: Optional[BaseException] = None
                drop_parked = suppress
                if self._defer_depth == 0:
                    parked = self._deferred_exc
                    self._deferred_exc = None
                    drop_parked = self._defer_suppress
                    self._suppress_grace = None
                    self._suppress_started = None
                    self._suppress_extras = 0
            # Raise the parked signal only when the region completed on its
            # own: a failing body keeps its own exception, and a suppressed
            # region (cleanup/drain) drops the parked signal entirely.
            if parked is not None and not drop_parked and not body_failed:
                raise parked

    # -- context manager -------------------------------------------------

    def __enter__(self) -> "CancellationScope":
        self.install_signal_handlers()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.restore_signal_handlers()


# -- thread-local binding -------------------------------------------------

_scope_local = threading.local()


def set_current_scope(scope: CancellationScope) -> None:
    """Bind ``scope`` to the current thread.

    Worker threads bind the scope of the run they belong to before executing
    a work item, so the runtime code can reach the cancellation token without
    a process-global registry.
    """
    _scope_local.scope = scope


def clear_current_scope() -> None:
    """Remove the scope bound to the current thread."""
    with contextlib.suppress(AttributeError):
        del _scope_local.scope


def current_scope() -> Optional[CancellationScope]:
    """Return the scope bound to the current thread (or ``None``)."""
    return getattr(_scope_local, "scope", None)


def current_token() -> Optional[CancellationToken]:
    """Return the cancellation token bound to the current thread (or ``None``)."""
    scope = current_scope()
    return scope.token if scope is not None else None


def exit_code_for_cancellation(exc: BaseException) -> int:
    """Return the conventional shell exit code for a cancelled run.

    ``130`` for ``SIGINT`` (128 + SIGINT) and ``143`` for ``SIGTERM``
    (128 + SIGTERM), matching what a shell reports for a signalled process.
    """
    if isinstance(exc, KeyboardInterrupt):
        return 128 + int(signal.SIGINT)
    return 128 + int(signal.SIGTERM)
