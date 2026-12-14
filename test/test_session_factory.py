"""A session factory whose ``connect()`` raises fails like a TCP connect failure (#229)."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from elke27_lib.client import Elke27Client
from elke27_lib.errors import Elke27ConnectionError
from elke27_lib.kernel_loop import E27Kernel, KernelError
from elke27_lib.linking_thread import E27Identity, E27LinkKeys
from elke27_lib.session_thread import (
    Session,
    SessionConfig,
    SessionInfo,
    SessionIOError,
    SessionState,
)
from elke27_lib.types import LinkKeys

KEYS = E27LinkKeys(tempkey_hex="00", linkkey_hex="11", linkhmac_hex="22")
IDENTITY = E27Identity(mn="0222", sn="001122334455", fwver="1.0", hwver="1.0", osver="1.0")
CONFIG = SessionConfig(host="panel.invalid", port=2101)
ZONE_REPORT = {"seq": 0, "zone": {"get_status": {"zone_id": 1, "BYPASSED": True, "error_code": 0}}}


class _RefusedSession(Session):
    def connect(self) -> SessionInfo:
        raise SessionIOError("connect refused") from ConnectionRefusedError()


class _BrokenSession(Session):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.closed = threading.Event()

    def connect(self) -> SessionInfo:
        raise RuntimeError("factory bug")

    def close(self) -> None:
        self.closed.set()
        super().close()


class _ReadySession(Session):
    def connect(self) -> SessionInfo:
        self.info = SessionInfo(session_id=1, session_key_hex="00", session_hmac_hex="00")
        self.state = SessionState.ACTIVE
        return self.info

    def start_auto_receive(self) -> None:
        return None


def _factory(refuse: list[bool]) -> Any:
    def _make(cfg: SessionConfig, identity: E27Identity, link_key_hex: str) -> Session:
        session_type = _RefusedSession if refuse[0] else _ReadySession
        return session_type(cfg, client_identity=identity, link_key_hex=link_key_hex)

    return _make


@pytest.mark.asyncio
async def test_a_refused_factory_connect_raises_kernel_error_and_a_later_connect_works() -> None:
    refuse = [True]
    sessions: list[Session] = []
    make = _factory(refuse)

    def _record(cfg: SessionConfig, identity: E27Identity, link_key_hex: str) -> Session:
        sessions.append(make(cfg, identity, link_key_hex))
        return sessions[-1]

    kernel = E27Kernel(session_factory=_record, skip_connect_bootstrap=True)

    with pytest.raises(KernelError, match="Session connect failed"):
        await kernel.connect(KEYS, client_identity=IDENTITY, session_config=CONFIG)

    refused_on_message = sessions[0].on_message
    assert refused_on_message is not None
    refused_on_message(ZONE_REPORT)
    assert kernel.state.zones == {}

    refuse[0] = False
    assert await kernel.connect(KEYS, client_identity=IDENTITY, session_config=CONFIG) is (
        SessionState.ACTIVE
    )
    assert kernel.state.panel.connected is True
    await kernel.close()


@pytest.mark.asyncio
async def test_a_refused_factory_connect_reaches_the_client_as_a_library_error() -> None:
    client = Elke27Client(session_factory=_factory([True]))

    with pytest.raises(Elke27ConnectionError):
        await client.async_connect("panel.invalid", 2101, LinkKeys("aa", "bb", "cc"))


@pytest.mark.asyncio
async def test_an_unexpected_factory_connect_error_propagates_and_releases_the_session() -> None:
    sessions: list[_BrokenSession] = []

    def _broken(cfg: SessionConfig, identity: E27Identity, link_key_hex: str) -> Session:
        sessions.append(_BrokenSession(cfg, client_identity=identity, link_key_hex=link_key_hex))
        return sessions[-1]

    kernel = E27Kernel(session_factory=_broken, skip_connect_bootstrap=True)

    with pytest.raises(RuntimeError, match="factory bug") as caught:
        await kernel.connect(KEYS, client_identity=IDENTITY, session_config=CONFIG)

    assert type(caught.value) is RuntimeError
    assert await asyncio.to_thread(sessions[0].closed.wait, 5)
    broken_on_message = sessions[0].on_message
    assert broken_on_message is not None
    broken_on_message(ZONE_REPORT)
    assert kernel.state.zones == {}
