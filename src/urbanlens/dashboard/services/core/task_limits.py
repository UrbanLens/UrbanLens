"""
Time limits for Celery tasks: a default per queue, a ceiling per queue, and a soft limit ``except Exception`` cannot swallow.

A task that declares no limit inherits its queue's default through :class:`QueueTimeLimits` (the
``task_annotations`` setting), so an interactive task no longer inherits the hour-long global limit.
``dashboard.checks.check_every_task_has_a_time_limit`` fails startup for a task whose limits are missing,
inverted, or above its queue's ceiling.

Billiard raises ``SoftTimeLimitExceeded``, an ``Exception``, from a signal handler, so every broad
``except Exception`` between the task and the code running when it fires swallows it and the task carries on
until the hard kill. :class:`UrbanLensTask` swaps that handler, for the duration of each task, for one raising
:class:`TaskSoftTimeLimit`, a ``BaseException``, which passes those handlers the way ``KeyboardInterrupt`` does, and converts it back to
``SoftTimeLimitExceeded`` at the task boundary so Celery records an ordinary failure. Code that wants to clean
up on a soft limit catches :data:`SOFT_TIME_LIMIT_ERRORS`.

No signal reaches a thread pool's tasks (``celery-worker-panels``), so each task also carries its soft limit as a
deadline that outbound calls check: a gateway request past it raises :class:`TaskSoftTimeLimit`, and one before it
waits no longer than the time left.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import signal
import threading
import time
from typing import TYPE_CHECKING, Any, NamedTuple

from celery import Task
from celery.exceptions import SoftTimeLimitExceeded

from urbanlens.dashboard.services.core.background_work import background_work, queue_is_background
from urbanlens.dashboard.services.sandbox.queues import Queue

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import FrameType


class QueueLimits(NamedTuple):
    """A plugin's queue: the default limits of its tasks, and the longest hard limit one may declare."""

    defaults: TimeLimits
    ceiling: int


class TimeLimits(NamedTuple):
    """A task's soft and hard time limits, in seconds."""

    soft: int
    hard: int


def queue_defaults() -> dict[str, TimeLimits]:
    """
    The limits a task on each queue gets when it declares none.

    Returns:
        Limits keyed by queue name. A queue missing here uses the global ``CELERY_TASK_*_TIME_LIMIT``.
    """
    from urbanlens.dashboard.plugins.points import QUEUE_LIMITS

    return {
        Queue.INTERACTIVE: TimeLimits(120, 150),
        Queue.PANEL_FETCH: TimeLimits(110, 130),
        # A video transcode waits up to ten minutes on ffmpeg (services/media/videos.py).
        Queue.SANDBOX: TimeLimits(720, 780),
        # Under the 3300-second overlap locks the hourly sweeps take.
        Queue.MAINTENANCE: TimeLimits(2700, 3000),
        **{queue: limits.defaults for queue, limits in QUEUE_LIMITS.as_dict().items()},
    }


#: The longest hard limit a task on any other queue may declare. A delivery is held through its countdown, its wait for
#: a pool slot and its run, so the broker's timeouts are sized from this, not this from them.
BATCH_CEILING_SECONDS = 6600


def queue_ceilings() -> dict[str, int]:
    """
    The longest hard limit a task on each queue may declare.

    Returns:
        Ceilings keyed by queue name. Every other queue is capped at :data:`BATCH_CEILING_SECONDS`.
    """
    from urbanlens.dashboard.plugins.points import QUEUE_LIMITS

    return {
        Queue.INTERACTIVE: 300,
        Queue.PANEL_FETCH: 300,
        Queue.SANDBOX: 900,
        Queue.MAINTENANCE: 3300,
        **{queue: limits.ceiling for queue, limits in QUEUE_LIMITS.as_dict().items()},
    }


def global_limits() -> TimeLimits:
    """The global limits from settings, used by queues without their own default."""
    from django.conf import settings

    return TimeLimits(settings.CELERY_TASK_SOFT_TIME_LIMIT, settings.CELERY_TASK_TIME_LIMIT)


def ceiling_for(queue: str) -> int:
    """
    The longest hard limit allowed on ``queue``.

    Args:
        queue: A queue name.

    Returns:
        The queue's ceiling, or :data:`BATCH_CEILING_SECONDS`.
    """
    return queue_ceilings().get(str(queue), BATCH_CEILING_SECONDS)


class QueueTimeLimits:
    """A ``task_annotations`` entry giving each task its queue's default limits, unless it declares its own."""

    def annotate(self, task: Task) -> dict[str, int] | None:
        """
        The limits to set on ``task``.

        Args:
            task: A task class being bound to the app.

        Returns:
            ``soft_time_limit``/``time_limit`` for whichever the task left unset, or None when it set both.
        """
        limits = queue_defaults().get(str(getattr(task, "queue", None) or ""), None) or global_limits()
        annotation: dict[str, int] = {}
        if task.soft_time_limit is None:
            annotation["soft_time_limit"] = limits.soft
        if task.time_limit is None:
            annotation["time_limit"] = max(limits.hard, annotation.get("soft_time_limit", task.soft_time_limit or 0) + 1)
        return annotation or None

    def annotate_any(self) -> None:
        """No annotation applies to every task regardless of name."""
        return


class TaskSoftTimeLimit(BaseException):
    """A task's soft time limit, raised past ``except Exception`` so the task stops rather than carrying on."""


#: Catch these to clean up on a soft limit, inside a task or in code a test calls directly.
SOFT_TIME_LIMIT_ERRORS: tuple[type[BaseException], ...] = (TaskSoftTimeLimit, SoftTimeLimitExceeded)


#: A ContextVar rather than a thread-local: the threads pool runs many tasks in one process.
_deadline: ContextVar[float | None] = ContextVar("urbanlens_task_deadline", default=None)


def current_task_deadline() -> float | None:
    """The running task's soft deadline as a ``time.monotonic()`` value, or None outside a task."""
    return _deadline.get()


@contextmanager
def task_deadline(deadline: float | None) -> Iterator[None]:
    """
    Hold outbound calls inside the block to ``deadline``, unless an earlier one is already in force.

    Args:
        deadline: A ``time.monotonic()`` value, or None to leave the current deadline as it is.

    Yields:
        Nothing.
    """
    current = _deadline.get()
    if deadline is None or (current is not None and current <= deadline):
        yield
        return
    token = _deadline.set(deadline)
    try:
        yield
    finally:
        _deadline.reset(token)


def check_task_deadline() -> None:
    """
    Raise :class:`TaskSoftTimeLimit` when the running task is past its soft limit.

    Raises:
        TaskSoftTimeLimit: The deadline has passed.
    """
    deadline = _deadline.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise TaskSoftTimeLimit


def within_task_deadline[T](timeout: T) -> T | float | tuple[float | None, ...]:
    """
    A ``requests`` timeout shortened so the call cannot outlast the running task's soft limit.

    ``requests`` bounds each phase, not the whole call, so a response trickling in can still run past it; the next
    outbound call then refuses.

    Args:
        timeout: A number, a ``(connect, read)`` tuple, or None.

    Returns:
        ``timeout`` unchanged outside a task, else each phase capped at the time left.
    """
    deadline = _deadline.get()
    if deadline is None:
        return timeout
    left = max(deadline - time.monotonic(), 0.001)
    if timeout is None:
        return left
    if isinstance(timeout, tuple):
        return tuple(left if phase is None else min(phase, left) for phase in timeout)
    if isinstance(timeout, int | float):
        return min(timeout, left)
    return timeout


def _raise_soft_limit(signum: int, frame: FrameType | None) -> None:
    raise TaskSoftTimeLimit


@contextmanager
def soft_limit_escapes_broad_handlers() -> Iterator[None]:
    """
    Raise :class:`TaskSoftTimeLimit` instead of ``SoftTimeLimitExceeded`` for the duration of the block.

    Only in a prefork child's main thread, where billiard installed its own handler; anywhere else (a web
    process, a thread pool, an eager test) the signal is left as it is. Billiard's handler is restored on the
    way out, so a limit that fires in Celery's own bookkeeping after the task body is reported as before.

    Yields:
        Nothing.
    """
    from billiard import pool

    signum = pool.SIG_SOFT_TIMEOUT
    replaced = signum is not None and threading.current_thread() is threading.main_thread() and signal.getsignal(signum) is pool.soft_timeout_sighandler
    if replaced:
        signal.signal(signum, _raise_soft_limit)
    try:
        yield
    finally:
        if replaced:
            signal.signal(signum, pool.soft_timeout_sighandler)


class UrbanLensTask(Task):
    """The base class of every task: a soft limit escapes broad handlers inside it, and is reported as a failure."""

    # Leave limits out of from_config so Task.bind() does not fill unset limits with globals before QueueTimeLimits runs.
    from_config = tuple(pair for pair in Task.from_config if pair[0] not in {"time_limit", "soft_time_limit"})

    @classmethod
    def on_bound(cls, app: Any) -> None:
        """Fall back to app-wide limits when no task annotation set them."""
        super().on_bound(app)
        if cls.time_limit is None:
            cls.time_limit = app.conf.task_time_limit
        if cls.soft_time_limit is None:
            cls.soft_time_limit = app.conf.task_soft_time_limit

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        soft = self._soft_limit()
        try:
            with soft_limit_escapes_broad_handlers(), task_deadline(None if soft is None else time.monotonic() + soft), background_work(queue_is_background(self._queue_name())):
                return super().__call__(*args, **kwargs)
        except TaskSoftTimeLimit as exc:
            raise SoftTimeLimitExceeded(f"{self.name} exceeded its soft time limit of {self.soft_time_limit}s") from exc

    def _queue_name(self) -> str | None:
        """The queue this run was delivered from, else the one the task declares; a follow-on may be sent elsewhere."""
        delivery = getattr(self.request, "delivery_info", None) or {}
        return delivery.get("routing_key") or getattr(self, "queue", None)

    def _soft_limit(self) -> float | None:
        """This run's soft limit: the one it was sent with, else the task's own."""
        timelimit = getattr(self.request, "timelimit", None) or (None, None)
        return timelimit[1] or self.soft_time_limit
