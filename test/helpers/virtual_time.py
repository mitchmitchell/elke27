"""Virtual event-loop time: a test that sleeps or times out in seconds takes none.

``@virtual_time`` runs an async test on ``VirtualLoop``. Its clock starts at a fixed
value and moves only when the loop has nothing ready to run and is about to sleep
until its next timer: the clock then jumps to that timer. Real time never moves it,
so a host pause (a VM snapshot, a frozen process) cannot expire a timer early,
reorder a timeout against the step it guards, or stretch a 5 s wait into minutes.

For tests whose only waiting is on loop timers and gates they set themselves. Code
that waits on another thread or a socket must not use it: the loop would jump over
the time that thread needs.
"""

from __future__ import annotations

import asyncio
import functools
import selectors
from collections.abc import Callable, Coroutine
from typing import Any, ParamSpec

START_S = 1000.0

P = ParamSpec("P")


class VirtualClock:
    """The loop's virtual time; ``virtual`` goes false while the loop shuts down."""

    def __init__(self) -> None:
        self.now = START_S
        self.jumps = 0
        self.virtual = True


class _JumpSelector(selectors.DefaultSelector):
    def __init__(self, clock: VirtualClock) -> None:
        super().__init__()
        self._clock = clock

    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        ready = super().select(0)
        if ready or timeout is None or timeout <= 0 or not self._clock.virtual:
            return ready
        self._clock.now += timeout
        self._clock.jumps += 1
        return super().select(0)


class VirtualLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        self.clock = VirtualClock()
        super().__init__(_JumpSelector(self.clock))

    def time(self) -> float:
        return self.clock.now if self.clock.virtual else super().time()

    async def shutdown_default_executor(self, *args: Any, **kwargs: Any) -> None:
        self.clock.virtual = False
        await super().shutdown_default_executor(*args, **kwargs)


def virtual_clock() -> VirtualClock:
    """The clock of the running loop, which must be a ``VirtualLoop``."""
    loop = asyncio.get_running_loop()
    assert isinstance(loop, VirtualLoop), "the test must be decorated with @virtual_time"
    return loop.clock


def virtual_time(test: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    """Run an async test on a ``VirtualLoop``; pytest sees a plain test function."""

    @functools.wraps(test)
    def _run(*args: P.args, **kwargs: P.kwargs) -> None:
        with asyncio.Runner(loop_factory=VirtualLoop) as runner:
            runner.run(test(*args, **kwargs))

    return _run
