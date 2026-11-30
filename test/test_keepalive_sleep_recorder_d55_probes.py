"""Decision 55 probes for #184: the sleep hook must be awaited with the recorded delay."""

from __future__ import annotations

import asyncio

import pytest

from test.helpers.keepalive_link import keepalive_link, until


@pytest.mark.asyncio
async def test_recorded_keepalive_delay_is_passed_to_the_sleep_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    parked = asyncio.Event()

    async def _sleep(delay: float) -> None:
        slept.append(delay)
        parked.set()
        await asyncio.Event().wait()

    link = keepalive_link(monkeypatch, sleep=_sleep)
    try:
        await link.connect()
        await until(lambda: parked.is_set() and bool(link.delays))
        assert slept == link.delays
        assert slept[-1] > 0
    finally:
        await link.kernel.close()
