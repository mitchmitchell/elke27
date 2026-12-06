import asyncio
import threading
import time
from collections.abc import Callable
from typing import ParamSpec, TypeVar

import pytest

from elke27_lib.outbound_loop import OutboundItem, OutboundPriority, OutboundQueue
from test.helpers.gates import wait_event
from test.helpers.virtual_time import elapse, virtual_clock, virtual_time

P = ParamSpec("P")
R = TypeVar("R")

INTERVAL_S = 0.05


async def _to_thread_inline(fn: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
    """Run ``fn`` on the event-loop thread so no executor call holds the virtual clock."""
    return fn(*args, **kwargs)


async def _throttled_send_gaps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    count: int,
    idle_s: float = 0.0,
    cadence_s: float = 0.0,
) -> list[float]:
    """Return adjacent ``send_fn`` start gaps on the virtual clock for a 50 ms, burst-1 queue.

    The caller runs on ``@virtual_time``, so the loop clock moves only from timer to timer
    and a host pause or CPU contention cannot stretch or shrink a measured gap (#214).
    ``asyncio.to_thread`` runs inline, so ``send_fn`` starts on the loop thread in the same
    step that the throttle releases the frame and no executor call stops the clock from
    jumping. The queue idles ``idle_s`` after start, then receives ``count`` items,
    sleeping ``cadence_s`` between enqueues when it is non-zero.
    """
    monkeypatch.setattr(asyncio, "to_thread", _to_thread_inline)
    loop = asyncio.get_running_loop()
    clock = virtual_clock()
    loop_thread = threading.get_ident()
    send_times: list[float] = []
    send_threads: list[int] = []
    done = asyncio.Event()

    def _send(payload: bytes) -> None:
        del payload
        send_times.append(clock.now)
        send_threads.append(threading.get_ident())
        if len(send_times) >= count:
            done.set()

    queue = OutboundQueue(loop=loop, send_fn=_send, min_interval_s=INTERVAL_S, max_burst=1)
    queue.start()
    try:
        if idle_s > 0:
            await asyncio.sleep(idle_s)
        for i in range(count):
            queue.enqueue(
                OutboundItem(
                    payload=b"x",
                    seq=i,
                    kind="request",
                    priority=OutboundPriority.NORMAL,
                    enqueued_at=clock.now,
                )
            )
            if cadence_s > 0:
                await asyncio.sleep(cadence_s)
        await wait_event(done, f"{count} throttled sends", timeout_s=3.0)
    finally:
        queue.stop()
    assert send_threads == [loop_thread] * len(send_times)
    return [b - a for a, b in zip(send_times, send_times[1:], strict=False)]


def _assert_spaced(deltas: list[float], count: int) -> None:
    """Every adjacent release is exactly one ``INTERVAL_S`` apart on the virtual clock."""
    assert deltas == [pytest.approx(INTERVAL_S, abs=1e-9)] * (count - 1), deltas


@virtual_time
async def test_outbound_queue_throttle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Back-to-back sends are spaced by exactly ``min_interval_s``, never more or less."""
    deltas = await _throttled_send_gaps(monkeypatch, count=5)
    _assert_spaced(deltas, 5)


@virtual_time
async def test_outbound_queue_throttle_paced_producer(monkeypatch: pytest.MonkeyPatch) -> None:
    """A producer enqueuing faster than ``min_interval_s`` still gets evenly spaced releases.

    Items arrive 20 ms apart, so each throttle call sees elapsed virtual time and the token
    refill rate decides the spacing.
    """
    deltas = await _throttled_send_gaps(monkeypatch, count=5, cadence_s=0.02)
    _assert_spaced(deltas, 5)


@virtual_time
async def test_outbound_queue_throttle_idle_does_not_bank_burst(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Idle time refills at most ``max_burst`` tokens, so a later burst is still spaced."""
    deltas = await _throttled_send_gaps(monkeypatch, count=4, idle_s=0.3)
    _assert_spaced(deltas, 4)


def _item(seq: int, enqueued_at: float) -> OutboundItem:
    """A normal-priority request frame for the throttle tests."""
    return OutboundItem(
        payload=b"x",
        seq=seq,
        kind="request",
        priority=OutboundPriority.NORMAL,
        enqueued_at=enqueued_at,
    )


@virtual_time
async def test_throttle_refills_after_a_throttled_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a throttled wait, a long idle gap refills the bucket so the next frame goes at once.

    The refill after the wait must be stamped on the loop clock: a frame released at
    once after 0.3 s idle, then one exactly ``INTERVAL_S`` later, pins both the refill
    time and the ``max_burst`` cap.
    """
    monkeypatch.setattr(asyncio, "to_thread", _to_thread_inline)
    loop = asyncio.get_running_loop()
    clock = virtual_clock()
    times: list[float] = []
    queue = OutboundQueue(
        loop=loop,
        send_fn=lambda _payload: times.append(clock.now),
        min_interval_s=INTERVAL_S,
        max_burst=1,
    )
    queue.start()
    try:
        queue.enqueue(_item(1, clock.now))
        queue.enqueue(_item(2, clock.now))
        await elapse(0.3)
        assert len(times) == 2
        enqueued_at = clock.now
        queue.enqueue(_item(3, enqueued_at))
        await elapse(0.001)
        assert times[2:] == [enqueued_at]
        queue.enqueue(_item(4, clock.now))
        await elapse(0.3)
        assert times[3] - times[2] == pytest.approx(INTERVAL_S, abs=1e-9)
    finally:
        queue.stop()


@virtual_time
async def test_throttle_burst_two_sends_two_at_once_then_spaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``max_burst=2`` allows two immediate sends, then one per interval."""
    monkeypatch.setattr(asyncio, "to_thread", _to_thread_inline)
    loop = asyncio.get_running_loop()
    clock = virtual_clock()
    times: list[float] = []
    queue = OutboundQueue(
        loop=loop,
        send_fn=lambda _payload: times.append(clock.now),
        min_interval_s=INTERVAL_S,
        max_burst=2,
    )
    queue.start()
    start = clock.now
    try:
        for seq in range(4):
            queue.enqueue(_item(seq, start))
        await elapse(0.5)
    finally:
        queue.stop()
    assert times == [
        pytest.approx(start, abs=1e-9),
        pytest.approx(start, abs=1e-9),
        pytest.approx(start + INTERVAL_S, abs=1e-9),
        pytest.approx(start + 2 * INTERVAL_S, abs=1e-9),
    ]


@pytest.mark.asyncio
async def test_outbound_queue_priority() -> None:
    loop = asyncio.get_running_loop()
    sent: list[str] = []
    done = asyncio.Event()

    def _send(payload: bytes) -> None:
        del payload

    def _make_on_sent(label: str) -> Callable[[float], None]:
        def _cb(_: float) -> None:
            sent.append(label)
            if len(sent) >= 4:
                done.set()

        return _cb

    queue = OutboundQueue(loop=loop, send_fn=_send, min_interval_s=0.01, max_burst=1)
    queue.start()

    queue.enqueue(
        OutboundItem(
            payload=b"n1",
            seq=1,
            kind="request",
            priority=OutboundPriority.NORMAL,
            enqueued_at=time.monotonic(),
            on_sent=_make_on_sent("n1"),
        )
    )
    queue.enqueue(
        OutboundItem(
            payload=b"n2",
            seq=2,
            kind="request",
            priority=OutboundPriority.NORMAL,
            enqueued_at=time.monotonic(),
            on_sent=_make_on_sent("n2"),
        )
    )
    queue.enqueue(
        OutboundItem(
            payload=b"n3",
            seq=3,
            kind="request",
            priority=OutboundPriority.NORMAL,
            enqueued_at=time.monotonic(),
            on_sent=_make_on_sent("n3"),
        )
    )
    queue.enqueue(
        OutboundItem(
            payload=b"h1",
            seq=99,
            kind="request",
            priority=OutboundPriority.HIGH,
            enqueued_at=time.monotonic(),
            on_sent=_make_on_sent("h1"),
        )
    )

    await asyncio.wait_for(done.wait(), timeout=2.0)
    assert "h1" in sent
    assert sent.index("h1") < sent.index("n3")


@pytest.mark.asyncio
async def test_outbound_queue_stop_fails_pending() -> None:
    loop = asyncio.get_running_loop()
    failed = asyncio.Event()

    def _send(payload: bytes) -> None:
        del payload

    def _on_fail(exc: BaseException) -> None:
        assert isinstance(exc, RuntimeError)
        failed.set()

    queue = OutboundQueue(loop=loop, send_fn=_send, min_interval_s=0.5, max_burst=1)
    queue.start()

    queue.enqueue(
        OutboundItem(
            payload=b"x",
            seq=1,
            kind="request",
            priority=OutboundPriority.NORMAL,
            enqueued_at=time.monotonic(),
            on_fail=_on_fail,
        )
    )

    queue.stop(fail_exc=RuntimeError("transport gone"))
    await asyncio.wait_for(failed.wait(), timeout=1.0)


@pytest.mark.asyncio
async def test_outbound_queue_cancel_pending_seq() -> None:
    loop = asyncio.get_running_loop()

    def _send(_payload: bytes) -> None:
        return None

    queue = OutboundQueue(loop=loop, send_fn=_send, min_interval_s=10.0, max_burst=1)
    queue.start()
    for seq in (10, 11):
        queue.enqueue(
            OutboundItem(
                payload=b"x",
                seq=seq,
                kind="request",
                priority=OutboundPriority.NORMAL,
                enqueued_at=time.monotonic(),
            )
        )
    await asyncio.sleep(0)
    assert queue.cancel_pending_seq(11) is True
    assert queue.cancel_pending_seq(11) is False
    assert queue.cancel_pending_seq(10) is True


@virtual_time
async def test_cancel_pending_seq_during_throttle_skips_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex P1 (#31): a frame dequeued but still throttling must be cancellable.

    On the virtual clock the first frame is sent at once and the second is dequeued
    and held in ``_throttle()`` for 0.2 s, so 0.1 s in it is mid-throttle whatever the
    host load.
    """
    monkeypatch.setattr(asyncio, "to_thread", _to_thread_inline)
    loop = asyncio.get_running_loop()
    clock = virtual_clock()
    sent: list[bytes] = []

    queue = OutboundQueue(loop=loop, send_fn=sent.append, min_interval_s=0.2, max_burst=1)
    queue.start()
    for seq, payload in ((1, b"first"), (2, b"second")):
        queue.enqueue(
            OutboundItem(
                payload=payload,
                seq=seq,
                kind="request",
                priority=OutboundPriority.NORMAL,
                enqueued_at=clock.now,
            )
        )

    await elapse(0.1)
    assert sent == [b"first"]
    assert queue._current_seq == 2
    assert not queue._sending

    assert queue.cancel_pending_seq(2) is True
    await elapse(0.4)
    assert sent == [b"first"]
    assert await queue.wait_idle(timeout_s=1.0)
    queue.stop()
