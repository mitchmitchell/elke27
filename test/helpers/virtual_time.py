"""Virtual event-loop time: a test that sleeps or times out in seconds takes none.

``@virtual_time`` runs an async test on ``VirtualLoop``. Its clock starts at a fixed
value and jumps to the next timer only when the loop is idle, nothing is ready to
run, and no ``run_in_executor`` or ``asyncio.to_thread`` call is outstanding. Real
time never moves it, so a host pause (a VM snapshot, a frozen process) cannot expire
a timer early, reorder a timeout against the step it guards, or stretch a 5 s wait
into minutes.

While executor work is outstanding, with no timer pending, or while the loop shuts
down, the loop blocks in real time on its selector as a normal loop does, so a
thread's result is waited for and no timer is jumped over it. Sockets and threads
that are not run through the loop's executor are not tracked: a test that waits on
one of them while a timer is pending would see the clock jump over the wait.
Set ``VirtualClock.auto_jump`` to false to hold that jump; time then moves only
when the test calls ``elapse``, so a real socket or raw thread can finish before
a timer is due, and a host pause still cannot expire the timer.
"""

from __future__ import annotations

import asyncio
import functools
import selectors
from collections.abc import Callable, Coroutine
from typing import Any, ParamSpec, TypeVar

START_S = 1000.0

P = ParamSpec("P")
T = TypeVar("T")


class VirtualClock:
    """The loop's virtual time; ``virtual`` goes false while the loop shuts down."""

    def __init__(self) -> None:
        self.now = START_S
        self.selects = 0
        self.executor_pending = 0
        self.virtual = True
        self.auto_jump = True


class _JumpSelector(selectors.DefaultSelector):
    def __init__(self, clock: VirtualClock) -> None:
        super().__init__()
        self._clock = clock

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        self._clock.selects += 1
        if (
            timeout is None
            or not self._clock.virtual
            or self._clock.executor_pending
            or not self._clock.auto_jump
        ):
            return super().select(timeout)
        ready = super().select(0)
        if ready or timeout <= 0:
            return ready
        self._clock.now += timeout
        return super().select(0)


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self.clock = VirtualClock()
        super().__init__(_JumpSelector(self.clock))

    def time(self) -> float:
        return self.clock.now if self.clock.virtual else super().time()

    def run_in_executor(
        self, executor: Any, func: Callable[..., T], *args: Any
    ) -> asyncio.Future[T]:
        future = super().run_in_executor(executor, func, *args)
        self.clock.executor_pending += 1
        future.add_done_callback(lambda _done: self._executor_finished())
        return future

    def _executor_finished(self) -> None:
        self.clock.executor_pending -= 1

    async def shutdown_default_executor(self, *args: Any, **kwargs: Any) -> None:
        self.clock.virtual = False
        await super().shutdown_default_executor(*args, **kwargs)


def virtual_clock() -> VirtualClock:
    """The clock of the running loop, which must be a ``VirtualLoop``."""
    loop = asyncio.get_running_loop()
    assert isinstance(loop, VirtualLoop), "the test must be decorated with @virtual_time"
    return loop.clock


async def elapse(dt: float) -> None:
    """Advance virtual time by ``dt`` seconds and let due timers run.

    Turns auto-jump on for this wait so a held clock still moves when asked.
    """
    clock = virtual_clock()
    jumping = clock.auto_jump
    clock.auto_jump = True
    try:
        await asyncio.sleep(dt)
    finally:
        clock.auto_jump = jumping


def virtual_time(test: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    """Run an async test on a ``VirtualLoop``; pytest sees a plain test function."""

    @functools.wraps(test)
    def _run(*args: P.args, **kwargs: P.kwargs) -> None:
        with asyncio.Runner(loop_factory=VirtualLoop) as runner:
            runner.run(test(*args, **kwargs))

    return _run
