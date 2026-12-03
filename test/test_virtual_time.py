import asyncio
import threading

import pytest

from test.helpers.gates import wait_event
from test.helpers.virtual_time import START_S, virtual_clock, virtual_time

HOST_PAUSE_S = 0.3


def _host_pause() -> None:
    threading.Event().wait(HOST_PAUSE_S)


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
