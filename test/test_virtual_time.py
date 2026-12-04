import asyncio
import threading

import pytest

from test.helpers.gates import wait_event
from test.helpers.virtual_time import START_S, VirtualClock, elapse, virtual_clock, virtual_time

HOST_PAUSE_S = 0.3


def _host_pause() -> None:
    threading.Event().wait(HOST_PAUSE_S)


async def _assert_a_thread_wake_blocks(*, virtual: bool, pending_timer: bool) -> None:
    """A raw thread wakes the loop after a short pause; select must not busy-spin."""
    clock = virtual_clock()
    loop = asyncio.get_running_loop()
    done: asyncio.Future[str] = loop.create_future()

    def _finish_later() -> None:
        _host_pause()
        loop.call_soon_threadsafe(done.set_result, "done")

    clock.virtual = virtual
    if pending_timer:
        loop.call_later(10.0, lambda: None)
    worker = threading.Thread(target=_finish_later)
    before = clock.selects
    worker.start()
    assert await done == "done"
    worker.join()
    assert clock.selects - before < 20


@pytest.mark.timeout(5)
@virtual_time
async def test_long_sleeps_and_timeouts_take_no_real_time() -> None:
    clock = virtual_clock()
    await asyncio.sleep(3600.0)
    assert clock.now - START_S == pytest.approx(3600.0)
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(30.0):
            await asyncio.Event().wait()
    assert clock.now - START_S == pytest.approx(3630.0)


@pytest.mark.timeout(5)
@virtual_time
async def test_host_pause_does_not_expire_a_timer() -> None:
    clock = virtual_clock()
    expired: list[str] = []
    armed = asyncio.Event()

    async def _guarded() -> None:
        try:
            async with asyncio.timeout(0.1):
                armed.set()
                await asyncio.Event().wait()
        except TimeoutError:
            expired.append("timeout")

    task = asyncio.create_task(_guarded())
    await wait_event(armed, "timeout armed")
    start = clock.now
    _host_pause()
    assert expired == []
    assert clock.now == start
    await task
    assert expired == ["timeout"]
    assert clock.now - start == pytest.approx(0.1)


@pytest.mark.timeout(5)
@virtual_time
async def test_timers_fire_in_deadline_order_across_a_host_pause() -> None:
    order: list[str] = []
    armed = [asyncio.Event(), asyncio.Event()]

    async def _after(delay: float, name: str, gate: asyncio.Event) -> None:
        gate.set()
        await asyncio.sleep(delay)
        order.append(name)

    tasks = [
        asyncio.create_task(_after(5.0, "late", armed[0])),
        asyncio.create_task(_after(1.0, "early", armed[1])),
    ]
    for gate in armed:
        await wait_event(gate, "timer armed")
    _host_pause()
    await asyncio.gather(*tasks)
    assert order == ["early", "late"]


@pytest.mark.timeout(5)
@virtual_time
async def test_timer_armed_during_a_thread_call_is_not_jumped_over() -> None:
    fired: list[str] = []
    armed = asyncio.Event()

    async def _timer() -> None:
        armed.set()
        await asyncio.sleep(1.0)
        fired.append("timer")

    task = asyncio.create_task(_timer())
    await wait_event(armed, "timer armed")
    await asyncio.to_thread(_host_pause)
    assert fired == []
    await task
    assert fired == ["timer"]


@pytest.mark.timeout(5)
@virtual_time
async def test_waiting_on_a_thread_blocks_instead_of_spinning() -> None:
    clock = virtual_clock()
    before = clock.selects
    await asyncio.to_thread(_host_pause)
    assert clock.selects - before < 20
    assert clock.executor_pending == 0


@pytest.mark.timeout(5)
@virtual_time
async def test_idle_loop_with_no_timer_blocks_instead_of_spinning() -> None:
    await _assert_a_thread_wake_blocks(virtual=True, pending_timer=False)


@pytest.mark.timeout(5)
@virtual_time
async def test_a_non_virtual_clock_with_a_timer_pending_blocks_instead_of_spinning() -> None:
    """When virtual is false and a timer is pending, select must block, not jump and spin.

    A raw thread wakes the loop after a short pause. executor_pending stays 0, so
    only the not-virtual clause should stop a busy-spin over the remaining timer.
    """
    await _assert_a_thread_wake_blocks(virtual=False, pending_timer=True)


@pytest.mark.timeout(5)
@pytest.mark.filterwarnings("error:The executor did not finishing joining:RuntimeWarning")
@virtual_time
async def test_loop_shutdown_joins_the_default_executor_without_a_timeout_warning() -> None:
    """shutdown_default_executor must turn virtual off so the join waits in real time."""
    await asyncio.to_thread(lambda: None)


@pytest.mark.timeout(5)
@virtual_time
async def test_loop_time_uses_real_time_when_the_clock_is_not_virtual() -> None:
    """A timer scheduled after virtual is off must complete in real time, not hang."""
    clock = virtual_clock()
    clock.virtual = False
    await asyncio.sleep(0.05)


@pytest.mark.timeout(5)
def test_shutdown_turns_virtual_off_before_joining_the_executor() -> None:
    """3.11 has no shutdown timeout, so the 300 s join warning cannot catch a missed flag."""
    holder: list[VirtualClock] = []

    @virtual_time
    async def _scenario() -> None:
        holder.append(virtual_clock())
        await asyncio.to_thread(lambda: None)

    _scenario()
    assert holder[0].virtual is False


@pytest.mark.timeout(5)
@virtual_time
async def test_a_held_clock_does_not_jump_a_timer_until_elapse() -> None:
    """With auto_jump off, a pending timer stays until the test elapses, even if a thread wakes the loop."""
    clock = virtual_clock()
    clock.auto_jump = False
    fired = asyncio.Event()
    loop = asyncio.get_running_loop()
    woke: asyncio.Future[None] = loop.create_future()
    loop.call_later(1.0, fired.set)

    def _wake_later() -> None:
        _host_pause()
        loop.call_soon_threadsafe(woke.set_result, None)

    worker = threading.Thread(target=_wake_later)
    worker.start()
    await woke
    worker.join()
    assert not fired.is_set()
    assert clock.now == START_S
    await elapse(1.0)
    await wait_event(fired, "held timer")
    assert clock.now == pytest.approx(START_S + 1.0)
