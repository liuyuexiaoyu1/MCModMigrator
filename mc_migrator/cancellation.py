"""Unified lightweight cooperative cancellation primitives for MCModMigrator.

Built strictly on Python standard library primitives (`threading`, `concurrent.futures`).
Guarantees:
- Independent per-run cancellation context (wraps/exposes `threading.Event` for compatibility)
- Dedicated `OperationCancelled` exception (never conflated with network/runtime errors)
- Interruptible waits (`sleep`, `wait_or_raise`, `wait_event`)
- Race-free file transaction boundary (`file_transaction()`) so no new file install/replace
  starts once cancelled, while any already-started atomic transaction completes or rolls back
- Bounded-window cancellable thread pool execution (`run_cancellable_pool`) that stops
  submitting new work, cancels queued futures, polls periodically instead of blocking
  indefinitely, and waits for all worker threads to exit cleanly
"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as cf_wait
from contextlib import contextmanager
import threading
import time
from typing import Any, Callable, Iterable, Optional


class OperationCancelled(Exception):
    """Raised when a migration operation is cooperatively cancelled by the user."""

    def __init__(self, reason: str = "用户已取消迁移"):
        super().__init__(reason)
        self.reason = reason


class CancellationToken:
    """Thread-safe cooperative cancellation token with transaction boundary coordination."""

    def __init__(self, event: Optional[threading.Event] = None):
        self._event: threading.Event = event if event is not None else threading.Event()
        self._lock = threading.RLock()
        self._tx_cond = threading.Condition(self._lock)
        self._active_tx = 0
        self._reason: str = ""
        self._cancelled_at: Optional[float] = None
        self._callbacks: list[Callable[[], None]] = []

    @property
    def event(self) -> threading.Event:
        return self._event

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason or "用户已取消迁移"

    @property
    def cancelled_at(self) -> Optional[float]:
        with self._lock:
            return self._cancelled_at

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    # Duck-type compatibility with threading.Event
    def is_set(self) -> bool:
        return self._event.is_set()

    def set(self) -> None:
        self.cancel()

    def cancel(self, reason: str = "用户已取消迁移") -> None:
        callbacks: list[Callable[[], None]] = []
        with self._lock:
            already = self._event.is_set()
            if not already:
                self._reason = reason or "用户已取消迁移"
                self._cancelled_at = time.monotonic()
                self._event.set()
                callbacks = list(self._callbacks)
            elif not self._reason and reason:
                self._reason = reason
        for cb in callbacks:
            try:
                cb()
            except Exception:
                pass

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise OperationCancelled(self.reason)

    def sleep(self, seconds: float) -> bool:
        """Sleep up to `seconds`, waking immediately on cancel. Returns True if cancelled."""
        if seconds <= 0:
            return self._event.is_set()
        return self._event.wait(timeout=seconds)

    def wait_or_raise(self, seconds: float) -> None:
        """Interruptible sleep that raises OperationCancelled immediately if cancelled."""
        if self._event.is_set():
            raise OperationCancelled(self.reason)
        if seconds > 0 and self._event.wait(timeout=seconds):
            raise OperationCancelled(self.reason)

    def wait_event(self, other_event: threading.Event, poll: float = 0.05) -> bool:
        """Wait until `other_event` is set or cancellation triggers.

        Returns True if `other_event` was set without cancellation, False if cancelled.
        """
        if self._event.is_set():
            return False
        if other_event.is_set():
            return not self._event.is_set()
        step = max(0.01, min(float(poll), 0.2))
        while True:
            if self._event.is_set():
                return False
            if other_event.wait(timeout=step):
                return not self._event.is_set()

    def register_callback(self, cb: Callable[[], None]) -> None:
        invoke_now = False
        with self._lock:
            if self._event.is_set():
                invoke_now = True
            elif cb not in self._callbacks:
                self._callbacks.append(cb)
        if invoke_now:
            try:
                cb()
            except Exception:
                pass

    def unregister_callback(self, cb: Callable[[], None]) -> None:
        with self._lock:
            try:
                self._callbacks.remove(cb)
            except ValueError:
                pass

    @contextmanager
    def file_transaction(self):
        """Coordinate cancellation with formal file installation/replacement transactions.

        - If cancellation was already requested before entering, raises OperationCancelled
          immediately so NO new file transaction starts.
        - Once entered, the atomic file install/replace runs to completion (or its own rollback)
          without mid-transaction interruption.
        """
        with self._lock:
            if self._event.is_set():
                raise OperationCancelled(self._reason or "用户已取消迁移")
            self._active_tx += 1
        try:
            yield
        finally:
            with self._lock:
                self._active_tx -= 1
                if self._active_tx == 0:
                    self._tx_cond.notify_all()

    @property
    def active_transactions(self) -> int:
        with self._lock:
            return self._active_tx

    def wait_transactions(self, timeout: Optional[float] = None) -> bool:
        deadline = None if timeout is None else (time.monotonic() + timeout)
        with self._lock:
            while self._active_tx > 0:
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return False
                    self._tx_cond.wait(timeout=rem)
                else:
                    self._tx_cond.wait(timeout=0.1)
            return True


_THREAD_LOCAL = threading.local()


def get_active_token() -> Optional[CancellationToken]:
    """Return the CancellationToken bound to the current thread, if any."""
    return getattr(_THREAD_LOCAL, "cancel_token", None)


@contextmanager
def bind_cancel_token(token: Optional[CancellationToken]):
    """Bind a CancellationToken to the current thread for transparent propagation."""
    prev = getattr(_THREAD_LOCAL, "cancel_token", None)
    _THREAD_LOCAL.cancel_token = token
    try:
        yield token
    finally:
        _THREAD_LOCAL.cancel_token = prev


def ensure_cancel_token(token_or_event: Any = None) -> CancellationToken:
    """Normalize a CancellationToken, threading.Event, or None into a CancellationToken."""
    if isinstance(token_or_event, CancellationToken):
        return token_or_event
    if isinstance(token_or_event, threading.Event):
        return CancellationToken(event=token_or_event)
    return CancellationToken()


def run_cancellable_pool(
    max_workers: int,
    items: Iterable[Any],
    worker_fn: Callable[[Any], Any],
    cancel_token: Optional[CancellationToken] = None,
    *,
    poll_interval: float = 0.05,
    on_submit: Optional[Callable[[int, Any], None]] = None,
    on_result: Optional[Callable[[int, Any, Any], None]] = None,
    on_error: Optional[Callable[[int, Any, Exception], None]] = None,
) -> dict[str, Any]:
    """Execute `worker_fn(item)` over `items` with bounded concurrency and prompt cancellation.

    Behavior on cancellation:
      1. Immediately stops submitting remaining items (recorded in `not_started_indices`).
      2. Cancels all queued futures that have not yet begun executing.
      3. Waits cooperatively (`poll_interval` bounded polling) for in-flight workers to finish
         and shuts down the pool with `wait=True, cancel_futures=True`, ensuring ZERO live
         background worker threads remain on return.
      4. Distinguishes `completed`, `cancelled_in_flight`, and `not_started` items cleanly.

    Returns a dict:
      {
        "results": dict[int, Any],         # idx -> return value for completed items
        "errors": dict[int, Exception],    # idx -> non-cancel exception
        "cancelled_in_flight": list[int],  # indices that started & exited via OperationCancelled
        "not_started": list[int],          # indices never submitted or cancelled before start
        "cancelled": bool,
      }
    """
    item_list = list(items)
    n_total = len(item_list)
    max_w = max(1, int(max_workers or 1))
    token = cancel_token
    step = max(0.01, min(float(poll_interval), 0.25))

    results: dict[int, Any] = {}
    errors: dict[int, Exception] = {}
    cancelled_in_flight: list[int] = []
    not_started: list[int] = []

    if n_total == 0:
        return {
            "results": results,
            "errors": errors,
            "cancelled_in_flight": cancelled_in_flight,
            "not_started": not_started,
            "cancelled": bool(token and token.is_cancelled()),
        }

    def _is_cancelled() -> bool:
        return token is not None and token.is_cancelled()

    def _guarded_worker(idx: int, item: Any):
        # Close submission-to-execution race window and bind per-thread token
        if token is not None and token.is_cancelled():
            raise OperationCancelled(token.reason)
        with bind_cancel_token(token):
            if token is not None and token.is_cancelled():
                raise OperationCancelled(token.reason)
            return worker_fn(item)

    pool = ThreadPoolExecutor(max_workers=max_w)
    pending: dict[Any, tuple[int, Any]] = {}
    next_idx = 0
    was_cancelled = False

    try:
        while next_idx < n_total or pending:
            if _is_cancelled():
                was_cancelled = True
                break

            # Keep up to `max_w` tasks in flight (bounded submission: zero giant backlog)
            while next_idx < n_total and len(pending) < max_w:
                if _is_cancelled():
                    was_cancelled = True
                    break
                idx = next_idx
                item = item_list[idx]
                next_idx += 1
                if on_submit is not None:
                    on_submit(idx, item)
                fut = pool.submit(_guarded_worker, idx, item)
                pending[fut] = (idx, item)

            if was_cancelled:
                break
            if not pending:
                break

            done, _ = cf_wait(pending.keys(), timeout=step, return_when=FIRST_COMPLETED)
            for fut in done:
                idx, item = pending.pop(fut)
                try:
                    val = fut.result()
                except OperationCancelled:
                    cancelled_in_flight.append(idx)
                    was_cancelled = True
                except Exception as exc:
                    errors[idx] = exc
                    if on_error is not None:
                        on_error(idx, item, exc)
                else:
                    results[idx] = val
                    if on_result is not None:
                        if _is_cancelled():
                            was_cancelled = True
                            cancelled_in_flight.append(idx)
                            results.pop(idx, None)
                        else:
                            try:
                                on_result(idx, item, val)
                            except OperationCancelled:
                                cancelled_in_flight.append(idx)
                                results.pop(idx, None)
                                was_cancelled = True
                            except Exception as exc:
                                errors[idx] = exc
                                results.pop(idx, None)
                                if on_error is not None:
                                    on_error(idx, item, exc)

        if was_cancelled:
            # 1. All unsubmitted items are strictly not_started
            for rem_idx in range(next_idx, n_total):
                not_started.append(rem_idx)

            # 2. Attempt to cancel any pending futures that have not yet started
            still_running: dict[Any, tuple[int, Any]] = {}
            for fut, (idx, item) in list(pending.items()):
                if fut.cancel():
                    not_started.append(idx)
                else:
                    still_running[fut] = (idx, item)

            # 3. Wait cleanly for already-running futures to unwind via cooperative cancellation
            while still_running:
                done, _ = cf_wait(still_running.keys(), timeout=step, return_when=FIRST_COMPLETED)
                for fut in done:
                    idx, item = still_running.pop(fut)
                    try:
                        val = fut.result()
                    except OperationCancelled:
                        cancelled_in_flight.append(idx)
                    except Exception as exc:
                        # Suppress secondary errors caused by cancellation unwind?
                        # Keep genuine pre-cancel errors if cancellation wasn't the cause;
                        # when cancelled, classify in-flight unwind cleanly.
                        cancelled_in_flight.append(idx)
                    else:
                        # Worker finished right as cancellation arrived, before on_result ran.
                        # Do NOT start new side effects (e.g. formal install); mark cancelled_in_flight.
                        cancelled_in_flight.append(idx)
    finally:
        # Always wait for every worker thread to exit cleanly before returning
        pool.shutdown(wait=True, cancel_futures=True)

    not_started.sort()
    cancelled_in_flight.sort()
    return {
        "results": results,
        "errors": errors,
        "cancelled_in_flight": cancelled_in_flight,
        "not_started": not_started,
        "cancelled": was_cancelled or _is_cancelled(),
    }
