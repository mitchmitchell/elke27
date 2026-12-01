"""One live session per kernel (PR A and PR B of the #78 rework), through public paths.

Each kernel runs on the ``keepalive_link`` harness: links are opened with
``E27Kernel.connect``, the panel side is played with ``PanelLink.receive``,
``drop`` and ``confirm``, and outcomes are read from link state, the kernel's
connection events and ``keepalive_stats``.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Mapping
from typing import Any

import pytest

from elke27_lib import linking_thread as linking
from elke27_lib import session_thread as session_mod
from elke27_lib.events import ConnectionStateChanged, Event
from elke27_lib.kernel_loop import KernelError
from elke27_lib.pending_loop import consume_outcome
from test.helpers.keepalive_link import (
    IDENTITY,
    IDLE_INTERVAL_S,
    KEYS,
    TIMEOUT_S,
    KeepaliveLink,
    PanelLink,
    keepalive_link,
    until,
)

ACTIVE = session_mod.SessionState.ACTIVE
DISCONNECTED = session_mod.SessionState.DISCONNECTED


def _record_connection_events(link: KeepaliveLink) -> list[tuple[bool, str | None]]:
    seen: list[tuple[bool, str | None]] = []

    def _record(evt: Event) -> None:
        assert isinstance(evt, ConnectionStateChanged)
        seen.append((evt.connected, evt.reason))

    link.kernel.subscribe(_record, kinds=[ConnectionStateChanged.KIND])
    return seen


def _queue_awaited_request(link: KeepaliveLink) -> int:
    kernel = link.kernel
    seq = kernel.next_seq()
    kernel.send_request_with_seq(
        seq,
        "system",
        "r_u_alive",
        {},
        pending=True,
        opaque=None,
        expected_route=("system", "r_u_alive"),
        expects_reply=False,
    )
    return seq


@pytest.mark.asyncio
async def test_second_connect_closes_the_first_session_before_the_new_one_comes_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    events = _record_connection_events(link)
    old = await link.connect()
    new = await link.connect()
    assert old.state is DISCONNECTED
    assert new.state is ACTIVE
    assert events == [(True, None), (False, "closed"), (True, None)]
    await link.kernel.close()
    assert new.state is DISCONNECTED
    assert link.kernel.state.panel.connected is False


@pytest.mark.asyncio
async def test_old_link_drop_after_a_reconnect_leaves_the_new_session_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    old = await link.connect()
    new = await link.connect()
    events = _record_connection_events(link)
    _queue_awaited_request(link)
    old.drop()
    assert link.kernel.state.panel.connected is True
    assert link.kernel.dispatcher.pending_count() == 1
    assert events == []
    assert new.disconnects == []
    await link.kernel.close()


@pytest.mark.asyncio
async def test_old_link_messages_after_a_reconnect_change_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    old = await link.connect()
    await link.connect()
    seq = _queue_awaited_request(link)
    old.receive({"seq": seq, "system": {"r_u_alive": {}}})
    assert link.kernel.dispatcher.pending_count() == 1
    await link.kernel.close()


@pytest.mark.asyncio
async def test_old_link_traffic_after_a_reconnect_does_not_rescue_the_new_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    old = await link.connect(max_missed=1)
    new = await link.connect(max_missed=1)
    await link.check_link()
    new.confirm(0)
    link.clock.advance(0.1)
    old.receive({"seq": 0, "area": {"get_status": {"area_id": 1}}})
    link.advance(TIMEOUT_S + 0.01)
    await until(lambda: len(new.disconnects) == 1)
    stats = link.stats
    assert stats.probe_timeouts == 1
    assert stats.rescued == 0
    await link.kernel.close()


@pytest.mark.asyncio
async def test_close_during_connect_installs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    events = _record_connection_events(link)
    gate = threading.Event()
    link.connect_gate = gate
    connecting = asyncio.create_task(link.connect())
    await until(lambda: len(link.links) == 1 and link.links[0].handshake_entered.is_set())
    await link.kernel.close()
    gate.set()
    with pytest.raises(KernelError, match="closed or superseded"):
        await connecting
    attempt = link.links[0]
    assert attempt.state is DISCONNECTED
    assert link.kernel.state.panel.connected is False
    assert events == []
    link.kernel.request_link_check()
    assert attempt.sent == []


@pytest.mark.asyncio
async def test_a_superseded_connect_is_closed_and_the_newer_one_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    gate = threading.Event()
    link.connect_gate = gate
    first = asyncio.create_task(link.connect())
    await until(lambda: len(link.links) == 1 and link.links[0].handshake_entered.is_set())
    second = await link.connect()
    gate.set()
    with pytest.raises(KernelError, match="closed or superseded"):
        await first
    assert link.links[0].state is DISCONNECTED
    assert second.state is ACTIVE
    assert link.kernel.state.panel.connected is True
    link.links[0].drop()
    assert link.kernel.state.panel.connected is True
    await link.kernel.close()


@pytest.mark.asyncio
async def test_connect_that_does_not_reach_active_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _handshake_without_active(self: PanelLink) -> session_mod.SessionInfo:
        self.handshake_entered.set()
        return self.info

    monkeypatch.setattr(PanelLink, "connect", _handshake_without_active)
    link = keepalive_link(monkeypatch)
    events = _record_connection_events(link)
    with pytest.raises(KernelError, match="not ACTIVE"):
        await link.connect()
    await link.kernel.close()
    assert events == []
    assert link.kernel.state.panel.connected is False


@pytest.mark.asyncio
async def test_a_failing_close_of_a_session_not_installed_still_reports_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _handshake_without_active(self: PanelLink) -> session_mod.SessionInfo:
        self.handshake_entered.set()
        return self.info

    def _close_fails(_self: PanelLink) -> None:
        raise OSError("socket close failed")

    monkeypatch.setattr(PanelLink, "connect", _handshake_without_active)
    monkeypatch.setattr(PanelLink, "close", _close_fails)
    link = keepalive_link(monkeypatch)
    with pytest.raises(KernelError, match="not ACTIVE"):
        await link.connect()
    assert link.kernel.state.panel.connected is False


@pytest.mark.asyncio
async def test_failed_replace_leaves_the_kernel_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    old = await link.connect()
    events = _record_connection_events(link)
    link.fail_connect = True
    with pytest.raises(KernelError, match="Session connect failed"):
        await link.connect()
    assert old.state is DISCONNECTED
    assert link.kernel.state.panel.connected is False
    assert events == [(False, "closed")]
    link.kernel.request_link_check()
    assert old.sent == []
    assert link.links[1].sent == []
    link.links[1].receive({"seq": 0, "session_id": 4242})
    assert link.kernel.state.panel.session_id != 4242
    await link.kernel.close()
    assert events == [(False, "closed")]


@pytest.mark.asyncio
async def test_reconnect_after_a_link_drop_reports_the_drop_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    old = await link.connect()
    events = _record_connection_events(link)
    old.drop()
    new = await link.connect()
    assert old.state is DISCONNECTED
    assert new.state is ACTIVE
    assert events == [(False, None), (True, None)]
    await link.kernel.close()


@pytest.mark.asyncio
async def test_cancelled_connect_leaves_no_installed_or_live_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    old = await link.connect()
    events = _record_connection_events(link)
    gate = threading.Event()
    link.connect_gate = gate
    connecting = asyncio.create_task(link.connect())
    await until(lambda: len(link.links) == 2 and link.links[1].handshake_entered.is_set())
    connecting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await connecting
    gate.set()
    orphan = link.links[1]
    await until(lambda: orphan.state is DISCONNECTED)
    assert old.state is DISCONNECTED
    assert link.kernel.state.panel.connected is False
    orphan.drop()
    orphan.receive({"seq": 0, "session_id": 4242})
    assert link.kernel.state.panel.session_id != 4242
    assert events == [(False, "closed")]
    link.kernel.request_link_check()
    assert orphan.sent == []
    assert old.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["close", "reconnect"])
async def test_a_frame_the_link_delivers_while_it_closes_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    real_close = PanelLink.close

    def _close_after_a_last_frame(self: PanelLink) -> None:
        if self.state is ACTIVE:
            self.receive({"seq": 0, "session_id": 4242, "zone": {"status": {"zone_id": 1}}})
        real_close(self)

    monkeypatch.setattr(PanelLink, "close", _close_after_a_last_frame)
    link = keepalive_link(monkeypatch)
    handled: list[object] = []
    link.kernel.register_handler(("zone", "status"), lambda msg, _ctx: handled.append(msg) or True)
    old = await link.connect()
    if how == "close":
        await link.kernel.close()
    else:
        await link.connect()
    assert old.state is DISCONNECTED
    assert handled == []
    assert link.kernel.state.panel.session_id != 4242
    await link.kernel.close()


class _SlowStop:
    """A keepalive sleep that, once cancelled, holds the loop until ``release`` is set."""

    def __init__(self) -> None:
        self.active = 0
        self.stopping = asyncio.Event()
        self.release = asyncio.Event()

    async def sleep(self, _delay: float) -> None:
        self.active += 1
        try:
            await asyncio.Event().wait()
        finally:
            self.stopping.set()
            await self.release.wait()
            self.active -= 1


async def _slow_stopping_link(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[KeepaliveLink, _SlowStop, PanelLink]:
    """A connected link whose keepalive loop sits in a sleep that stops slowly."""
    slow = _SlowStop()
    link = keepalive_link(monkeypatch, sleep=slow.sleep)
    old = await link.connect()
    old.state = DISCONNECTED
    slow.release.set()
    link.kernel.request_link_check()
    await until(lambda: slow.active == 1)
    slow.release.clear()
    slow.stopping.clear()
    old.state = ACTIVE
    return link, slow, old


def _identity_noting(reached: asyncio.Event) -> linking.E27Identity:
    """An identity that sets ``reached`` when ``connect()`` reads its ``sn``.

    The ``sn`` check is the last read ``connect()`` makes on the loop before it
    calls ``_release_session``, and no ``await`` lies between them. Once
    ``reached`` is set, the connecting task runs on without yielding until it
    parks on the in-flight teardown, so a waiter woken by ``reached`` always
    finds it joined. A worker-thread seam such as ``load_features_blocking``
    sits behind an ``await`` and cannot give that order. If the check moves past
    the teardown, ``reached`` cannot fire while the teardown is held and the
    overlap tests fail on the ``until`` timeout; a move ahead of an ``await``
    would lose the order, so keep this gate next to that check.
    """

    class _Noting(linking.E27Identity):
        def __getattribute__(self, name: str) -> object:
            if name == "sn":
                reached.set()
            return super().__getattribute__(name)

    return _Noting(IDENTITY.mn, IDENTITY.sn, IDENTITY.fwver, IDENTITY.hwver, IDENTITY.osver)


async def _connect_noting(link: KeepaliveLink, reached: asyncio.Event) -> None:
    cfg = session_mod.SessionConfig(
        host="198.51.100.1",
        port=1,
        keepalive_enabled=True,
        keepalive_interval_s=IDLE_INTERVAL_S,
        keepalive_timeout_s=TIMEOUT_S,
        keepalive_max_missed=1,
    )
    await link.kernel.connect(KEYS, session_config=cfg, client_identity=_identity_noting(reached))


async def _close_noting(link: KeepaliveLink, reached: asyncio.Event) -> None:
    reached.set()
    await link.kernel.close()


@pytest.mark.asyncio
async def test_two_overlapping_closes_both_return_and_report_closed_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link, slow, old = await _slow_stopping_link(monkeypatch)
    events = _record_connection_events(link)
    first = asyncio.create_task(link.kernel.close())
    await until(slow.stopping.is_set)
    reached = asyncio.Event()
    second = asyncio.create_task(_close_noting(link, reached))
    await until(reached.is_set)
    slow.release.set()
    await first
    await second
    assert old.state is DISCONNECTED
    assert events == [(False, "closed")]


@pytest.mark.asyncio
async def test_connect_overlapping_a_close_comes_up_with_nothing_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link, slow, old = await _slow_stopping_link(monkeypatch)
    events = _record_connection_events(link)
    closing = asyncio.create_task(link.kernel.close())
    await until(slow.stopping.is_set)
    reached = asyncio.Event()
    connecting = asyncio.create_task(_connect_noting(link, reached))
    await until(reached.is_set)
    slow.release.set()
    await closing
    await connecting
    new = link.links[-1]
    assert old.state is DISCONNECTED
    assert old.closes == 1
    assert new is not old
    assert new.state is ACTIVE
    assert link.kernel.state.panel.connected is True
    assert events == [(False, "closed"), (True, None)]
    await link.kernel.close()


@pytest.mark.asyncio
async def test_connect_overlapping_a_connect_supersedes_it_and_closes_the_old_link_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link, slow, old = await _slow_stopping_link(monkeypatch)
    events = _record_connection_events(link)
    first = asyncio.create_task(link.connect())
    await until(slow.stopping.is_set)
    reached = asyncio.Event()
    second = asyncio.create_task(_connect_noting(link, reached))
    await until(reached.is_set)
    slow.release.set()
    with pytest.raises(KernelError, match="closed or superseded"):
        await first
    await second
    assert old.state is DISCONNECTED
    assert old.closes == 1
    assert len(link.links) == 2
    assert link.links[1].state is ACTIVE
    assert link.kernel.state.panel.connected is True
    assert events == [(False, "closed"), (True, None)]
    await link.kernel.close()


@pytest.mark.asyncio
async def test_close_while_features_load_installs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    events = _record_connection_events(link)
    entered = threading.Event()
    gate = threading.Event()

    def _load_features(_modules: object = None) -> None:
        entered.set()
        gate.wait(timeout=5.0)

    monkeypatch.setattr(link.kernel, "load_features_blocking", _load_features)
    connecting = asyncio.create_task(link.connect())
    await until(entered.is_set)
    await link.kernel.close()
    gate.set()
    with pytest.raises(KernelError, match="closed or superseded"):
        await connecting
    assert link.links == []
    assert link.kernel.state.panel.connected is False
    assert events == []


@pytest.mark.asyncio
async def test_close_during_the_replace_teardown_installs_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link, slow, old = await _slow_stopping_link(monkeypatch)
    events = _record_connection_events(link)
    connecting = asyncio.create_task(link.connect())
    await until(slow.stopping.is_set)
    reached = asyncio.Event()
    closing = asyncio.create_task(_close_noting(link, reached))
    await until(reached.is_set)
    slow.release.set()
    with pytest.raises(KernelError, match="closed or superseded"):
        await connecting
    await closing
    assert old.state is DISCONNECTED
    assert len(link.links) == 1
    assert link.kernel.state.panel.connected is False
    assert events == [(False, "closed")]


@pytest.mark.asyncio
async def test_a_close_cancelled_while_it_joins_returns_only_once_the_link_is_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link, slow, old = await _slow_stopping_link(monkeypatch)
    events = _record_connection_events(link)
    first = asyncio.create_task(link.kernel.close())
    await until(slow.stopping.is_set)
    reached = asyncio.Event()
    state_when_cancelled: list[session_mod.SessionState] = []

    async def _second_close() -> None:
        try:
            await _close_noting(link, reached)
        except asyncio.CancelledError:
            state_when_cancelled.append(old.state)
            raise

    second = asyncio.create_task(_second_close())
    await until(reached.is_set)
    second.cancel("operator stop")
    slow.release.set()
    with pytest.raises(asyncio.CancelledError, match="operator stop"):
        await second
    await first
    assert state_when_cancelled == [DISCONNECTED]
    assert events == [(False, "closed")]


def _hold_first_features_load(
    monkeypatch: pytest.MonkeyPatch, link: KeepaliveLink
) -> tuple[threading.Event, threading.Event]:
    """Block only the first ``load_features_blocking`` call until the gate is set."""
    entered = threading.Event()
    gate = threading.Event()
    calls: list[object] = []

    def _load_features(_modules: object = None) -> None:
        calls.append(_modules)
        if len(calls) == 1:
            entered.set()
            gate.wait(timeout=5.0)

    monkeypatch.setattr(link.kernel, "load_features_blocking", _load_features)
    return entered, gate


@pytest.mark.asyncio
async def test_a_connect_superseded_while_features_load_leaves_the_newer_session_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    events = _record_connection_events(link)
    entered, gate = _hold_first_features_load(monkeypatch, link)
    first = asyncio.create_task(link.connect())
    await until(entered.is_set)
    second = await link.connect()
    gate.set()
    with pytest.raises(KernelError, match="closed or superseded"):
        await first
    assert link.links == [second]
    assert second.state is ACTIVE
    assert link.kernel.state.panel.connected is True
    assert events == [(True, None)]
    await link.kernel.close()


@pytest.mark.asyncio
async def test_a_connect_superseded_while_features_load_leaves_the_newer_handshake_owned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    events = _record_connection_events(link)
    entered, gate = _hold_first_features_load(monkeypatch, link)
    first = asyncio.create_task(link.connect())
    await until(entered.is_set)
    handshake = threading.Event()
    link.connect_gate = handshake
    second_connect = asyncio.create_task(link.connect())
    await until(lambda: len(link.links) == 1 and link.links[0].handshake_entered.is_set())
    gate.set()
    with pytest.raises(KernelError, match="closed or superseded"):
        await first
    handshake.set()
    second = await second_connect
    assert second.state is ACTIVE
    second.drop()
    assert link.kernel.state.panel.connected is False
    assert events == [(True, None), (False, None)]
    await link.kernel.close()


def _queue_command(
    link: KeepaliveLink,
) -> tuple[asyncio.Future[Mapping[str, Any]], asyncio.Event]:
    """Queue a command the way ``Elke27Client`` does: a reply waiter, a sent event,
    and the queued path that writes it once the kernel is idle."""
    kernel = link.kernel
    seq = kernel.next_seq()
    future = kernel.pending_responses.create(
        seq,
        command_key="zone_get_status",
        expected_route=("zone", "get_status"),
        loop=asyncio.get_running_loop(),
    )
    sent = asyncio.Event()
    kernel.register_sent_event(seq, sent)
    kernel.send_request_with_seq(
        seq,
        "zone",
        "get_status",
        {"zone_id": 1},
        pending=True,
        opaque=None,
        expected_route=("zone", "get_status"),
    )
    return future, sent


def _direct_waiter(
    link: KeepaliveLink,
) -> tuple[int, asyncio.Future[Mapping[str, Any]], asyncio.Event]:
    """Take a seq for a direct frame and register its reply waiter and sent event."""
    kernel = link.kernel
    seq = kernel.next_seq()
    future = kernel.pending_responses.create(
        seq,
        command_key="system_r_u_alive",
        expected_route=("system", "r_u_alive"),
        loop=asyncio.get_running_loop(),
    )
    sent = asyncio.Event()
    kernel.register_sent_event(seq, sent)
    return seq, future, sent


def _write_direct(link: KeepaliveLink, seq: int) -> None:
    """Write frame ``seq`` on the direct (``expects_reply=False``) path."""
    link.kernel.send_request_with_seq(
        seq,
        "system",
        "r_u_alive",
        {},
        pending=True,
        opaque=None,
        expected_route=("system", "r_u_alive"),
        expects_reply=False,
    )


def _send_direct_frame(
    link: KeepaliveLink,
) -> tuple[asyncio.Future[Mapping[str, Any]], asyncio.Event]:
    """Write a direct frame with a reply waiter and a sent event, so its send failure
    is observable."""
    seq, future, sent = _direct_waiter(link)
    _write_direct(link, seq)
    return future, sent


async def _close_consuming(link: KeepaliveLink, *futures: asyncio.Future[Any]) -> None:
    await link.kernel.close()
    for future in futures:
        consume_outcome(future)


@pytest.mark.asyncio
async def test_old_link_late_send_failure_after_a_reconnect_leaves_the_new_session_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    old = await link.connect()
    old_future, _ = _queue_command(link)
    new = await link.connect()
    events = _record_connection_events(link)
    future, sent = _queue_command(link)
    old.fail(0)
    assert new.disconnects == []
    assert new.state is ACTIVE
    assert link.kernel.state.panel.connected is True
    assert events == []
    assert not future.done()
    assert not sent.is_set()
    assert link.kernel.dispatcher.pending_count() == 1
    await _close_consuming(link, old_future, future)


@pytest.mark.asyncio
async def test_old_link_late_probe_failure_leaves_the_new_keepalive_and_commands_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    old = await link.connect()
    await link.check_link()
    new = await link.connect()
    future, _ = _queue_command(link)
    queued, _ = _queue_command(link)
    before = link.stats
    old.fail(0)
    assert link.stats == before
    assert new.disconnects == []
    assert len(new.sent) == 1
    assert not future.done()
    assert not queued.done()
    assert link.kernel.dispatcher.pending_count() == 1
    new.receive({"seq": new.seq(0), "zone": {"get_status": {"zone_id": 1}}})
    await until(lambda: len(new.sent) == 2)
    await _close_consuming(link, future, queued)


@pytest.mark.asyncio
async def test_a_send_failure_on_the_current_session_still_disconnects_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    current = await link.connect()
    future, sent = _queue_command(link)
    err = current.fail(0)
    assert current.disconnects == [err]
    await until(future.done)
    assert future.exception() is err
    assert sent.is_set()
    await link.kernel.close()


@pytest.mark.asyncio
async def test_a_second_send_failure_on_a_disconnected_session_does_not_disconnect_it_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    current = await link.connect()
    _queue_awaited_request(link)
    _queue_awaited_request(link)
    err = current.fail(0)
    current.fail(1)
    assert current.disconnects == [err]
    await link.kernel.close()


@pytest.mark.asyncio
async def test_a_non_io_failure_of_a_direct_frame_fails_only_that_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    current = await link.connect()
    kernel = link.kernel
    active, _ = _queue_command(link)
    direct, sent = _send_direct_frame(link)
    err = current.fail(1, RuntimeError("boom"))
    assert sent.is_set()
    await until(direct.done)
    assert direct.exception() is err
    assert current.disconnects == []
    assert current.state is ACTIVE
    assert not active.done()
    assert kernel.dispatcher.pending_count() == 1
    await _close_consuming(link, active)


@pytest.mark.asyncio
async def test_old_link_late_failure_on_the_direct_path_changes_nothing_on_the_new_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    old = await link.connect()
    _queue_awaited_request(link)
    new = await link.connect()
    events = _record_connection_events(link)
    _queue_awaited_request(link)
    old.fail(0)
    assert new.disconnects == []
    assert link.kernel.state.panel.connected is True
    assert link.kernel.dispatcher.pending_count() == 1
    assert events == []
    await link.kernel.close()


@pytest.mark.asyncio
async def test_a_send_failure_while_the_session_closes_still_releases_its_waiter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link, slow, old = await _slow_stopping_link(monkeypatch)
    future, sent = _queue_command(link)
    closing = asyncio.create_task(link.kernel.close())
    await until(slow.stopping.is_set)
    err = old.fail(0)
    assert sent.is_set()
    await until(future.done)
    assert future.exception() is err
    assert old.disconnects == []
    slow.release.set()
    await closing
    assert old.state is DISCONNECTED


@pytest.mark.asyncio
async def test_a_direct_frame_failure_while_the_session_closes_has_no_session_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link, slow, old = await _slow_stopping_link(monkeypatch)
    direct, sent = _send_direct_frame(link)
    frame = len(old.sent) - 1
    closing = asyncio.create_task(link.kernel.close())
    await until(slow.stopping.is_set)
    err = old.fail(frame)
    assert sent.is_set()
    await until(direct.done)
    assert direct.exception() is err
    assert old.disconnects == []
    slow.release.set()
    await closing
    assert old.state is DISCONNECTED


@pytest.mark.asyncio
async def test_a_queued_write_that_raises_while_the_session_closes_has_no_session_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link, slow, old = await _slow_stopping_link(monkeypatch)
    closing = asyncio.create_task(link.kernel.close())
    await until(slow.stopping.is_set)
    err = session_mod.SessionIOError("write raised")
    old.raise_sends = err
    future, sent = _queue_command(link)
    assert sent.is_set()
    await until(future.done)
    assert future.exception() is err
    assert old.disconnects == []
    slow.release.set()
    await closing
    assert old.state is DISCONNECTED


@pytest.mark.asyncio
async def test_a_direct_write_that_raises_while_the_session_closes_has_no_session_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link, slow, old = await _slow_stopping_link(monkeypatch)
    closing = asyncio.create_task(link.kernel.close())
    await until(slow.stopping.is_set)
    err = session_mod.SessionIOError("write raised")
    old.raise_sends = err
    seq, future, sent = _direct_waiter(link)
    with pytest.raises(KernelError) as raised:
        _write_direct(link, seq)
    assert raised.value.__cause__ is err
    assert sent.is_set()
    await until(future.done)
    assert future.exception() is err
    assert old.disconnects == []
    slow.release.set()
    await closing
    assert old.state is DISCONNECTED


@pytest.mark.asyncio
async def test_a_queued_write_that_raises_on_the_current_session_still_disconnects_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    current = await link.connect()
    err = session_mod.SessionIOError("write raised")
    current.raise_sends = err
    future, sent = _queue_command(link)
    assert current.disconnects == [err]
    assert sent.is_set()
    await until(future.done)
    assert future.exception() is err
    await link.kernel.close()


@pytest.mark.asyncio
async def test_a_direct_write_that_raises_on_the_current_session_still_disconnects_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link = keepalive_link(monkeypatch)
    current = await link.connect()
    err = session_mod.SessionIOError("write raised")
    current.raise_sends = err
    seq, future, sent = _direct_waiter(link)
    with pytest.raises(KernelError) as raised:
        _write_direct(link, seq)
    assert raised.value.__cause__ is err
    assert current.disconnects == [err]
    assert sent.is_set()
    await until(future.done)
    assert future.exception() is err
    await link.kernel.close()
