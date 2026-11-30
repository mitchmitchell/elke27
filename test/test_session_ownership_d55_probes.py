"""Tester D55 probes for #188: an older attempt that ends after a newer connect owns
the kernel must not take the newer session's ownership away."""

from __future__ import annotations

import asyncio
import threading

import pytest

from elke27_lib import session_thread as session_mod
from elke27_lib.events import ConnectionStateChanged, Event
from elke27_lib.kernel_loop import KernelError
from test.helpers.keepalive_link import KeepaliveLink, keepalive_link, until

ACTIVE = session_mod.SessionState.ACTIVE


def _record(link: KeepaliveLink) -> list[tuple[bool, str | None]]:
    seen: list[tuple[bool, str | None]] = []

    def _on(evt: Event) -> None:
        assert isinstance(evt, ConnectionStateChanged)
        seen.append((evt.connected, evt.reason))

    link.kernel.subscribe(_on, kinds=[ConnectionStateChanged.KIND])
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("older_fails", "older_error"),
    [(False, "closed or superseded"), (True, "Session connect failed")],
    ids=["superseded", "handshake-fails"],
)
async def test_an_older_attempt_ending_late_leaves_the_newer_session_owned(
    monkeypatch: pytest.MonkeyPatch, older_fails: bool, older_error: str
) -> None:
    link = keepalive_link(monkeypatch)
    events = _record(link)
    first_gate = threading.Event()
    link.connect_gate = first_gate
    link.fail_connect = older_fails
    first = asyncio.create_task(link.connect())
    await until(lambda: len(link.links) == 1 and link.links[0].handshake_entered.is_set())
    second_gate = threading.Event()
    link.connect_gate = second_gate
    second_connect = asyncio.create_task(link.connect())
    await until(lambda: len(link.links) == 2 and link.links[1].handshake_entered.is_set())
    first_gate.set()
    with pytest.raises(KernelError, match=older_error):
        await first
    second_gate.set()
    second = await second_connect
    assert second.state is ACTIVE
    assert link.kernel.state.panel.connected is True
    second.drop()
    assert link.kernel.state.panel.connected is False
    assert events == [(True, None), (False, None)]
    await link.kernel.close()
