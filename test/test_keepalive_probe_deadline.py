"""A keepalive probe's reply deadline starts when it is sent, not queued (#151).

Most tests run the real ``Session`` and ``E27Kernel`` against
``test.helpers.panel_simulator`` and check public results only: connection
events, ``keepalive_stats``, and when the panel actually received each probe.
The one documented exception, a probe stuck in the queue past the send wait, is
exercised with a short ``KeepaliveTestHooks.send_wait_s``. The tests whose waiting
is only on the send-wait timer (the 30 s production default, a wedged queue that
disconnects, a probe failed by a disconnect, an abandoned probe) and the two on
a write that lands right at the send-wait deadline use ``keepalive_link`` on a
virtual loop clock. The three cases that need the real outbound queue also run
on that clock, with auto-jump held so a real socket or receive thread is not
jumped over, and with time advanced only by ``elapse`` after an event, so a
host pause of the test machine cannot change the outcome (#199, #210).
"""

from __future__ import annotations

import asyncio
import gc
import logging
from collections.abc import Callable
from typing import Any

import pytest

from elke27_lib.events import ConnectionStateChanged, Event
from elke27_lib.kernel_loop import E27Kernel, KeepaliveTestHooks
from test.helpers.gates import wait_event
from test.helpers.keepalive_link import keepalive_link, until
from test.helpers.panel_simulator import IDENTITY, LINK_KEYS, PanelSimulator
from test.helpers.virtual_time import elapse, virtual_clock, virtual_time

PROBE_TIMEOUT_S = 0.25
COMMAND_TIMEOUT_S = 1.0
SEND_WAIT_S = 0.4
WEDGED_COMMAND_TIMEOUT_S = 100.0
DISCONNECT_MARGIN_S = 0.6


def _held_kernel_clock() -> Callable[[], float]:
    clock = virtual_clock()
    clock.auto_jump = False
    return lambda: clock.now


def _arm_panel_gate(event: asyncio.Event) -> Callable[[], None]:
    loop = asyncio.get_running_loop()

    def _set() -> None:
        loop.call_soon_threadsafe(event.set)

    return _set


@pytest.mark.timeout(5)
@virtual_time
async def test_probe_queued_behind_unanswered_command_is_not_a_miss_until_sent() -> None:
    """A probe waiting behind an unanswered command is not a miss until it is sent."""
    with PanelSimulator() as panel:
        panel.drop_probe_replies = 2
        command_written = asyncio.Event()
        probe_seen = asyncio.Event()
        panel.on_command = _arm_panel_gate(command_written)
        panel.on_probe = _arm_panel_gate(probe_seen)
        kernel = E27Kernel(
            skip_connect_bootstrap=True,
            request_timeout_s=COMMAND_TIMEOUT_S,
            request_max_retries=0,
            now_monotonic=_held_kernel_clock(),
        )
        drops: list[int] = []

        def _on_event(evt: Event) -> None:
            if isinstance(evt, ConnectionStateChanged) and not evt.connected:
                drops.append(panel.probes)

        kernel.subscribe(_on_event, kinds=[ConnectionStateChanged.KIND])
        await kernel.connect(
            LINK_KEYS,
            client_identity=IDENTITY,
            session_config=panel.session_config(interval_s=30.0, timeout_s=PROBE_TIMEOUT_S),
        )
        try:
            kernel.request(("area", "get_status"), area_id=1)
            await wait_event(command_written, "unanswered command written")
            kernel.request_link_check()
            await until(lambda: kernel.keepalive_stats.probe_in_flight)
            await elapse(COMMAND_TIMEOUT_S * 0.8)
            assert panel.probes == 0
            assert kernel.keepalive_stats.misses == 0
            assert drops == []

            await elapse(COMMAND_TIMEOUT_S * 0.2 + 0.05)
            await wait_event(probe_seen, "first probe reached the panel")
            assert kernel.keepalive_stats.misses == 0
            await elapse(PROBE_TIMEOUT_S * 0.7)
            assert kernel.keepalive_stats.misses == 0
            await elapse(PROBE_TIMEOUT_S * 0.5)
            await until(lambda: kernel.keepalive_stats.misses >= 1)
            await until(lambda: panel.probes >= 2)
            await elapse(PROBE_TIMEOUT_S * 1.2)
            await until(lambda: kernel.keepalive_stats.misses >= 2 and bool(drops))
            assert panel.probes == 2
            assert drops[0] == 2
        finally:
            await kernel.close()


async def _connect_wedged(
    panel: PanelSimulator,
    *,
    send_wait_s: float = SEND_WAIT_S,
    command_timeout_s: float = WEDGED_COMMAND_TIMEOUT_S,
) -> tuple[E27Kernel, list[int]]:
    """Connect with a short send wait, then hold the queue with an unanswered command."""
    kernel = E27Kernel(
        skip_connect_bootstrap=True,
        request_timeout_s=command_timeout_s,
        request_max_retries=0,
        now_monotonic=_held_kernel_clock(),
        keepalive_test_hooks=KeepaliveTestHooks(send_wait_s=send_wait_s),
    )
    drops: list[int] = []

    def _on_event(evt: Event) -> None:
        if isinstance(evt, ConnectionStateChanged) and not evt.connected:
            drops.append(panel.probes)

    kernel.subscribe(_on_event, kinds=[ConnectionStateChanged.KIND])
    await kernel.connect(
        LINK_KEYS,
        client_identity=IDENTITY,
        session_config=panel.session_config(interval_s=30.0, timeout_s=PROBE_TIMEOUT_S),
    )
    command_written = asyncio.Event()
    panel.on_command = _arm_panel_gate(command_written)
    kernel.request(("area", "get_status"), area_id=1)
    await wait_event(command_written, "wedging command written")
    return kernel, drops


@pytest.mark.timeout(5)
@virtual_time
async def test_probe_stuck_past_send_wait_counts_as_miss_and_disconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wedged queue: two send waits, two misses, then a disconnect.

    The probe is never written. It misses at one send wait, the follow-up probe
    misses at the second, and only then does the link drop, at ``2 * SEND_WAIT_S``
    after the link check and not before.
    """
    link = keepalive_link(monkeypatch, send_wait_s=SEND_WAIT_S)
    session = await link.connect(max_missed=2)
    link.kernel.request_link_check()
    await session.frames(1)
    await link.elapse(2 * SEND_WAIT_S - 0.1)
    assert session.disconnects == []
    assert link.stats.misses == 1
    await link.elapse(0.2)
    assert link.stats.misses == 2
    assert link.stats.probes_sent == 0
    assert len(session.disconnects) == 1
    await link.kernel.close()


@pytest.mark.timeout(5)
@virtual_time
async def test_inbound_after_probe_queued_rescues_send_wait_miss() -> None:
    """Same wedge, but the panel sends something after the probe is queued."""
    with PanelSimulator() as panel:
        kernel, drops = await _connect_wedged(panel)
        try:
            kernel.request_link_check()
            await until(lambda: kernel.keepalive_stats.probe_in_flight)
            await elapse(SEND_WAIT_S / 2)
            seen_at = kernel.state.panel.last_message_at
            panel.send_unsolicited()
            await until(lambda: kernel.state.panel.last_message_at != seen_at)
            await elapse(3 * SEND_WAIT_S + DISCONNECT_MARGIN_S)
            assert drops == []
            assert panel.probes == 0
            assert kernel.keepalive_stats.misses == 0
        finally:
            await kernel.close()


@pytest.mark.timeout(5)
@virtual_time
async def test_production_send_wait_does_not_miss_a_probe_still_queued_after_five_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The production send wait is 30 s, so a 5 s queue wait is not a miss.

    This uses the real default (no ``KeepaliveTestHooks.send_wait_s``) on a
    virtual loop clock, so the 30 s costs no real time and a host pause cannot
    expire it early. A change of that default from 30 s to 5 s fails at the 8 s
    check; a probe still unwritten after the default fails it once 30 s are up.
    """
    link = keepalive_link(monkeypatch)
    session = await link.connect()
    link.kernel.request_link_check()
    await session.frames(1)
    await link.elapse(8.0)
    assert link.stats.probes_failed == 0
    assert link.stats.misses == 0
    assert link.stats.probes_sent == 0
    assert session.disconnects == []
    await link.elapse(21.0)
    assert link.stats.probes_failed == 0
    assert session.disconnects == []
    await link.elapse(1.5)
    assert link.stats.probes_failed == 1
    assert link.stats.misses == 1
    assert len(session.disconnects) == 1
    assert session.cancelled == [session.seq(0)]
    await link.kernel.close()


@pytest.mark.timeout(5)
@virtual_time
async def test_unforced_probe_is_queued_once_the_idle_interval_elapses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe is due after the configured idle interval, without a forced link check."""
    link = keepalive_link(monkeypatch, send_wait_s=30.0, sleep=asyncio.sleep)
    session = await link.connect(interval_s=1.0)
    assert session.sent == []
    await until(lambda: bool(link.delays))
    assert link.delays[0] == pytest.approx(1.0, abs=0.05)
    await link.elapse(0.9)
    assert session.sent == []
    await link.elapse(0.2)
    await session.frames(1)
    assert link.stats.probes_sent == 0
    await link.kernel.close()


def _assert_no_probe_left_marked_sent(kernel: E27Kernel, panel: PanelSimulator) -> None:
    """Every probe the panel received has been answered and forgotten as sent."""
    assert panel.probe_seqs
    for seq in panel.probe_seqs:
        assert seq is not None
        assert not kernel.was_request_sent(seq)


async def _assert_next_probe_goes_out_alone(kernel: E27Kernel, panel: PanelSimulator) -> None:
    """A fresh link check sends exactly one probe, so no stale probe is left queued."""
    probes_before = panel.probes
    sent_before = kernel.keepalive_stats.probes_sent
    replies_before = kernel.keepalive_stats.replies
    next_probe = asyncio.Event()
    panel.on_probe = _arm_panel_gate(next_probe)
    kernel.request_link_check()
    await elapse(0.1)
    await wait_event(next_probe, "reconnect probe reached the panel")
    await until(lambda: kernel.keepalive_stats.replies > replies_before)
    await elapse(0.2)
    assert panel.probes == probes_before + 1
    assert kernel.keepalive_stats.probes_sent == sent_before + 1
    _assert_no_probe_left_marked_sent(kernel, panel)


@pytest.mark.timeout(5)
@virtual_time
async def test_probe_abandoned_after_send_wait_miss_never_reaches_panel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a send-wait miss, only the follow-up probe is ever written.

    Send wait 1.0 s. The first probe is never written, so it misses at 1.0 s and
    is cancelled on the link; the follow-up probe is queued and, once the panel
    link frees up, is the only probe written. The abandoned probe stays unsent.
    """
    link = keepalive_link(monkeypatch, send_wait_s=1.0)
    session = await link.connect(max_missed=2)
    link.kernel.request_link_check()
    await session.frames(1)
    await link.elapse(1.1)
    await session.frames(2)
    assert link.stats.misses == 1
    assert session.disconnects == []
    assert session.cancelled == [session.seq(0)]
    session.confirm(1)
    session.reply(1)
    await link.elapse(0.5)
    assert link.stats.replies == 1
    assert link.stats.probes_sent == 1
    assert link.stats.misses == 1
    assert link.stats.consecutive_missed == 0
    assert not link.kernel.was_request_sent(session.seq(0))
    link.kernel.request_link_check()
    await session.frames(3)
    session.confirm(2)
    session.reply(2)
    await link.elapse(0.2)
    assert link.stats.probes_sent == 2
    assert link.stats.replies == 2
    assert len(session.sent) == 3
    assert session.cancelled == [session.seq(0)]
    await link.kernel.close()


@pytest.mark.timeout(5)
@virtual_time
async def test_probe_abandoned_after_rescue_never_reaches_panel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a rescued send wait, the abandoned probe is cancelled and never written.

    Send wait 0.4 s, inbound traffic at 0.2 s rescues the link, and the probe that
    was never written is abandoned. The next link check sends exactly one probe.
    """
    link = keepalive_link(monkeypatch, send_wait_s=SEND_WAIT_S)
    session = await link.connect(max_missed=2)
    link.kernel.request_link_check()
    await session.frames(1)
    await link.elapse(SEND_WAIT_S / 2)
    session.receive({"seq": 0, "system": {"r_u_alive": {}}})
    await link.elapse(2.0)
    assert session.disconnects == []
    assert link.stats.misses == 0
    assert link.stats.probes_sent == 0
    assert session.cancelled == [session.seq(0)]
    link.kernel.request_link_check()
    await session.frames(2)
    session.confirm(1)
    session.reply(1)
    await link.elapse(0.2)
    assert link.stats.probes_sent == 1
    assert link.stats.replies == 1
    assert len(session.sent) == 2
    assert session.cancelled == [session.seq(0)]
    await link.kernel.close()


@pytest.mark.timeout(5)
@virtual_time
async def test_probe_holding_slot_with_stalled_write_disconnects_and_leaves_nothing_queued() -> (
    None
):
    """A probe that owns the in-flight slot but is never written is cancelled, not sent later.

    ``outbound_min_interval_s=1.0`` stalls every write after the first for a
    second, so the probe that takes the free slot is not written within its 0.5 s
    send wait. With the default miss budget of 2 the link drops after the second
    0.5 s send wait. The cancelled probe gives up its write and the follow-up
    probe's write slot is at 2.0 s, so no probe may reach the panel. Without the
    cancel, the stale probe's stalled write goes out at 1.0 s after the first probe
    was written, just before the second send wait ends, and the panel's reply to it
    rescues the link, so no disconnect happens. A reconnect then sends exactly one
    fresh probe.
    """
    with PanelSimulator() as panel:
        kernel = E27Kernel(
            skip_connect_bootstrap=True,
            outbound_min_interval_s=1.0,
            now_monotonic=_held_kernel_clock(),
            keepalive_test_hooks=KeepaliveTestHooks(send_wait_s=0.5),
        )
        drops: list[str | None] = []

        def _on_event(evt: Event) -> None:
            if isinstance(evt, ConnectionStateChanged) and not evt.connected:
                drops.append(evt.err_msg)

        kernel.subscribe(_on_event, kinds=[ConnectionStateChanged.KIND])
        session_config = panel.session_config(interval_s=30.0, timeout_s=PROBE_TIMEOUT_S)
        await kernel.connect(LINK_KEYS, client_identity=IDENTITY, session_config=session_config)
        try:
            first_probe = asyncio.Event()
            panel.on_probe = _arm_panel_gate(first_probe)
            kernel.request_link_check()
            await until(lambda: kernel.keepalive_stats.probe_in_flight)
            await elapse(0.1)
            await wait_event(first_probe, "first probe reached the panel")
            await until(lambda: kernel.keepalive_stats.replies == 1)
            await elapse(0.05)
            assert panel.probes == 1

            kernel.request_link_check()
            await until(lambda: kernel.keepalive_stats.probe_in_flight)
            await elapse(0.55)
            await until(lambda: kernel.keepalive_stats.misses == 1)
            assert drops == []
            await elapse(0.55)
            await until(lambda: bool(drops))
            assert drops[0]
            assert kernel.keepalive_stats.misses == 2
            assert panel.probes == 1
            assert kernel.keepalive_stats.probes_sent == panel.probes

            await kernel.connect(LINK_KEYS, client_identity=IDENTITY, session_config=session_config)
            await _assert_next_probe_goes_out_alone(kernel, panel)
            assert panel.probes == 2
            assert kernel.keepalive_stats.probes_sent == panel.probes
        finally:
            await kernel.close()


@pytest.mark.timeout(5)
@virtual_time
async def test_queued_probe_failed_by_disconnect_does_not_leak_future_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe failed by link loss before send must not log an unretrieved future."""
    link = keepalive_link(monkeypatch, send_wait_s=30.0)
    session = await link.connect()
    loop = asyncio.get_running_loop()
    leaked: list[str] = []
    previous_handler = loop.get_exception_handler()

    def _capture(running: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        message = str(context.get("message", ""))
        if "Future exception was never retrieved" in message:
            leaked.append(message)
        if previous_handler is not None:
            previous_handler(running, context)
        else:
            running.default_exception_handler(context)

    loop.set_exception_handler(_capture)
    try:
        link.kernel.request_link_check()
        await session.frames(1)
        await link.elapse(0.3)
        session.drop()
        await wait_event(link.disconnect_seen, "link drop")
        await link.elapse(0.3)
        gc.collect()
        assert link.stats.probes_sent == 0
        assert link.stats.probes_failed == 1
        assert leaked == []
    finally:
        loop.set_exception_handler(previous_handler)
        await link.kernel.close()


@pytest.mark.timeout(5)
@virtual_time
async def test_queued_probe_failed_by_disconnect_is_not_counted_as_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe still queued when the link drops wakes as not sent."""
    link = keepalive_link(monkeypatch, send_wait_s=30.0)
    session = await link.connect()
    link.kernel.request_link_check()
    await session.frames(1)
    await link.elapse(0.3)
    session.drop()
    await wait_event(link.disconnect_seen, "link drop")
    await link.elapse(0.3)
    assert link.stats.probes_sent == 0
    assert link.stats.probes_failed == 1
    assert not link.kernel.was_request_sent(session.seq(0))
    await link.kernel.close()


@pytest.mark.timeout(5)
@virtual_time
async def test_probe_written_in_same_pass_as_send_wait_timeout_counts_as_sent(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A probe the transport writes in the loop pass where its send wait expires is sent.

    With a zero send wait the timeout fires on the first pass after the probe is
    queued. ``confirm_soon`` makes the link report the write in a callback
    queued when the probe is sent, so the confirmation runs before that timeout
    reaches the probe. The probe must read its own write stamp, count as sent,
    and accept its reply: no miss, no failed probe, nothing cancelled.
    """
    caplog.set_level(logging.DEBUG, logger="elke27_lib.kernel_loop")
    link = keepalive_link(monkeypatch, send_wait_s=0.0)
    old = await link.connect(max_missed=1)
    old.confirm_soon = True
    link.kernel.request_link_check()
    await until(lambda: link.stats.probes_sent == 1)
    assert "write confirmed as its 0.0s send wait ended" in caplog.text
    old.reply(0)
    await until(lambda: link.stats.replies == 1)
    stats = link.stats
    assert stats.misses == 0
    assert stats.probes_failed == 0
    assert stats.probe_timeouts == 0
    assert old.cancelled == []
    assert old.disconnects == []
    assert not link.kernel.was_request_sent(old.seq(0))
    await link.kernel.close()


@pytest.mark.timeout(5)
@virtual_time
async def test_probe_written_one_pass_after_send_wait_timeout_is_abandoned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write reported only after the send-wait timeout reached the probe is too late.

    The probe is abandoned: its queued frame is cancelled on the link, it counts
    as a failed probe and a miss, and the late confirmation changes nothing.
    """
    link = keepalive_link(monkeypatch, send_wait_s=0.0)
    old = await link.connect(max_missed=1)
    link.kernel.request_link_check()
    await until(lambda: link.stats.probes_failed == 1)
    old.confirm(0)
    stats = link.stats
    assert stats.probes_sent == 0
    assert stats.misses == 1
    assert stats.probes_failed == 1
    assert old.cancelled == [old.seq(0)]
    assert len(old.disconnects) == 1
    await link.kernel.close()
