"""Security round 1 (D2-D8) regression tests. Dummy values only.

The tests go through the public API (``async_connect``, ``async_execute``,
``async_disconnect``, discovery scans, ``Session.connect``/``recv_json``) with
only the transport faked, and assert on public state, the wire and the logs.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import gc
import json
import logging
import socket
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any, cast

import pytest

import elke27_lib.client as client_mod
import elke27_lib.kernel_loop as kernel_mod
import elke27_lib.loop_bridge_thread as loop_bridge_mod
from elke27_lib import hello_thread as hello_mod
from elke27_lib import linking_thread as linking
from elke27_lib import session_thread as session_mod
from elke27_lib.client import MAX_PAGED_BLOCK_COUNT, Elke27Client
from elke27_lib.discovery import AIOELKDiscovery, async_discover_host
from elke27_lib.errors import (
    E27HelloTimeout,
    E27ProtocolError,
    Elke27DisconnectedError,
    ProtocolError,
)
from elke27_lib.events import ConnectionStateChanged
from elke27_lib.framing_loop import frame_build
from elke27_lib.hello_thread import SessionKeys
from elke27_lib.kernel_loop import DEFAULT_EVENT_QUEUE_MAXLEN, E27Kernel
from elke27_lib.link_deadline import LinkDeadline
from elke27_lib.linking_thread import E27LinkKeys
from elke27_lib.loop_bridge_thread import LoopHopClosed, LoopHopTimeout
from elke27_lib.presentation_loop import encrypt_schema0_envelope
from elke27_lib.provisioning import Credentials
from elke27_lib.session_thread import Session, SessionConfig, SessionInfo
from elke27_lib.states import AreaState
from elke27_lib.types import ClientConfig, LinkKeys
from test.helpers.diagnostics_dummies import SYSTEM_GET_ATTRIBS_DUMMY

DUMMY_A = "DUMMYSECRETAAAA1111"
DUMMY_B = "DUMMYSECRETBBBB2222"
DUMMY_C = "DUMMYSECRETCCCC3333"
DUMMY_PIN = 424242
HOST = "198.51.100.1"
KEYS = LinkKeys("aa", "bb", "cc")


def _outbound_is_authenticate(msg: dict[str, Any]) -> bool:
    if "authenticate" in msg:
        return True
    control = msg.get("control")
    return isinstance(control, dict) and "authenticate" in control


def _panel_auth_reply(msg: dict[str, Any], *, error_code: int) -> dict[str, Any]:
    seq = msg["seq"]
    control = msg.get("control")
    if isinstance(control, dict) and "authenticate" in control:
        return {"seq": seq, "control": {"authenticate": {"error_code": error_code}}}
    return {"seq": seq, "authenticate": {"error_code": error_code}}


# ---------------------------------------------------------------- fake transport


class _FakePanel:
    """The panel behind a fake transport: records the wire and answers requests.

    Only ``session.Session`` is replaced; the kernel, dispatch and client are real.
    """

    def __init__(self) -> None:
        self.sessions: list[_FakeSession] = []
        # accept | refuse | silent | hold
        self.auth: str = "accept"
        self.held: list[tuple[_FakeSession, dict[str, Any]]] = []
        # (domain, name) -> reply builder; overrides the default empty ack.
        self.overrides: dict[tuple[str, str], Callable[[dict[str, Any]], dict[str, Any]]] = {}
        self.hold_routes: set[tuple[str, str]] = set()

    @property
    def session(self) -> _FakeSession:
        return self.sessions[-1]

    def wire(self) -> list[dict[str, Any]]:
        return [m for s in self.sessions for m in s.sent]

    def auth_requests(self, session: _FakeSession | None = None) -> list[dict[str, Any]]:
        sent = (session or self.session).sent
        return [m for m in sent if "authenticate" in m]

    def drop_link(self) -> None:
        self.session.on_disconnected(session_mod.SessionIOError("link dropped"))

    def release_held(self) -> None:
        for session, reply in self.held:
            session.on_message(reply)
        self.held.clear()

    def reply(self, session: _FakeSession, msg: dict[str, Any]) -> None:
        loop = asyncio.get_running_loop()
        if _outbound_is_authenticate(msg):
            if self.auth == "silent":
                return
            code = 11008 if self.auth == "refuse" else 0
            reply = _panel_auth_reply(msg, error_code=code)
            if self.auth == "hold":
                self.held.append((session, reply))
                return
            loop.call_soon(session.on_message, reply)
            return
        seq = msg["seq"]
        domain = next(k for k in msg if k not in ("seq", "session_id"))
        name = next(iter(msg[domain]))
        build = self.overrides.get((domain, name))
        if (domain, name) in self.hold_routes:
            self.held.append((session, {"seq": seq, domain: {name: {"error_code": 0}}}))
            return
        if build is not None:
            reply = build(msg)
        elif name == "get_configured":
            body = {"block_id": 1, "block_count": 1, "error_code": 0, f"{domain}s": []}
            reply = {"seq": seq, domain: {name: body}}
        else:
            reply = {"seq": seq, domain: {name: {"error_code": 0}}}
        loop.call_soon(session.on_message, reply)


class _FakeSession:
    def __init__(self, panel: _FakePanel) -> None:
        self.panel = panel
        self.state = session_mod.SessionState.ACTIVE
        self.info = SessionInfo(
            session_id=11 + len(panel.sessions), session_key_hex="00", session_hmac_hex="11"
        )
        self.wire_log_suppress_seqs: object = None
        self.on_message: Any = None
        self.on_disconnected: Any = None
        self.on_idle: Any = None
        self.sent: list[dict[str, Any]] = []
        panel.sessions.append(self)

    def connect(self) -> SessionInfo:
        return self.info

    def bind_loop(self, *_args: object, **_kwargs: object) -> None:
        return None

    def enable_outbound_queue(self, **_kwargs: object) -> None:
        return None

    def start_auto_receive(self) -> None:
        return None

    def send_json(
        self,
        msg: dict[str, Any],
        *,
        priority: object = None,
        on_sent: Callable[[float], None] | None = None,
        on_fail: Callable[[BaseException], None] | None = None,
    ) -> None:
        del priority, on_fail
        self.sent.append(msg)
        if on_sent is not None:
            on_sent(time.monotonic())
        self.panel.reply(self, msg)

    def close(self) -> None:
        self.state = session_mod.SessionState.DISCONNECTED


@pytest.fixture
def panel(monkeypatch: pytest.MonkeyPatch) -> _FakePanel:
    fake = _FakePanel()

    def _factory(*, cfg: object, client_identity: object, link_key_hex: str) -> _FakeSession:
        del cfg, client_identity, link_key_hex
        return _FakeSession(fake)

    monkeypatch.setattr(session_mod, "Session", _factory)
    return fake


class _Clock:
    """Monotonic clock with a settable outage jump."""

    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.monotonic() + self.offset


async def _until(cond: Callable[[], bool], timeout_s: float = 1.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.005)


async def _settle() -> None:
    await asyncio.sleep(0.05)


def _pin_messages(wire: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in wire if str(DUMMY_PIN) in json.dumps(m)]


# ---------------------------------------------------------------- D2


@pytest.mark.parametrize(
    "obj",
    [
        LinkKeys(tempkey_hex=DUMMY_A, linkkey_hex=DUMMY_B, linkhmac_hex=DUMMY_C),
        E27LinkKeys(tempkey_hex=DUMMY_A, linkkey_hex=DUMMY_B, linkhmac_hex=DUMMY_C),
        SessionKeys(session_id=7, session_key_hex=DUMMY_B, hmac_key_hex=DUMMY_C),
        SessionInfo(session_id=7, session_key_hex=DUMMY_B, session_hmac_hex=DUMMY_C),
        Credentials(access_code=DUMMY_A, pass_phrase=DUMMY_B),
    ],
    ids=["LinkKeys", "E27LinkKeys", "SessionKeys", "SessionInfo", "Credentials"],
)
def test_secret_types_hide_secrets_in_repr(obj: object) -> None:
    for text in (repr(obj), str(obj)):
        for dummy in (DUMMY_A, DUMMY_B, DUMMY_C):
            assert dummy not in text


def test_link_keys_to_json_unchanged() -> None:
    keys = LinkKeys(tempkey_hex=DUMMY_A, linkkey_hex=DUMMY_B, linkhmac_hex=DUMMY_C)
    assert keys.to_json() == {
        "tempkey_hex": DUMMY_A,
        "linkkey_hex": DUMMY_B,
        "linkhmac_hex": DUMMY_C,
    }


@pytest.mark.asyncio
async def test_link_credentials_hidden_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    """The credentials the client hands to ``kernel.link`` hide both fields."""
    kernel = E27Kernel()
    client = Elke27Client(kernel=kernel)
    seen: list[str] = []

    async def fake_link(panel: object, identity: object, creds: object, **_k: object) -> Any:
        seen.append(repr(creds))
        return E27LinkKeys(tempkey_hex=DUMMY_C, linkkey_hex=DUMMY_C, linkhmac_hex=DUMMY_C)

    monkeypatch.setattr(kernel, "link", fake_link)
    identity = linking.E27Identity(mn="1", sn="2", fwver="0", hwver="0", osver="0")
    with contextlib.suppress(Exception):  # only the creds repr matters here
        await client.async_link(
            HOST,
            2101,
            access_code=DUMMY_A,
            passphrase=DUMMY_B,
            client_identity=identity,
        )
    assert seen
    assert DUMMY_A not in seen[0] and DUMMY_B not in seen[0]


# ---------------------------------------------------------------- D3


@pytest.mark.asyncio
async def test_inbound_debug_log_redacts_pin_and_user_pin_not_stored(
    panel: _FakePanel, caplog: pytest.LogCaptureFixture
) -> None:
    kernel = E27Kernel()
    client = Elke27Client(kernel=kernel)
    await client.async_connect(HOST, 2101, KEYS)
    caplog.set_level(logging.DEBUG)
    panel.session.on_message(
        {"user": {"get_attribs": {"user_id": 1, "name": "U1", "pin": DUMMY_PIN}}}
    )
    assert str(DUMMY_PIN) not in caplog.text
    assert "Inbound message" in caplog.text
    user = kernel.state.users[1]
    assert user.pin is None
    assert user.has_pin is True
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_inbound_log_not_built_without_debug(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = logging.getLogger("elke27.test.nodebug")
    log.setLevel(logging.INFO)
    client = Elke27Client(logger=log)
    await client.async_connect(HOST, 2101, KEYS)
    calls: list[object] = []
    monkeypatch.setattr(kernel_mod, "redact_for_diagnostics", lambda m: calls.append(m) or m)
    panel.session.on_message({"user": {"get_attribs": {"user_id": 1, "pin": 1}}})
    assert calls == []
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_inbound_debug_log_redacts_system_get_attribs(
    panel: _FakePanel, caplog: pytest.LogCaptureFixture
) -> None:
    kernel = E27Kernel()
    client = Elke27Client(kernel=kernel)
    await client.async_connect(HOST, 2101, KEYS)
    caplog.set_level(logging.DEBUG)
    attribs = dict(SYSTEM_GET_ATTRIBS_DUMMY)
    panel.session.on_message({"seq": 1, "system": {"get_attribs": attribs}})
    log_text = caplog.text
    assert str(attribs["cloud_pw"]) not in log_text
    assert str(attribs["cloud_url"]) not in log_text
    assert str(attribs["access"]) not in log_text
    assert str(attribs["long"]) not in log_text
    assert "Inbound message" in log_text
    assert "***" in log_text
    assert "password_required" in log_text
    assert "password_required': False" in log_text
    await client.async_disconnect()


# ---------------------------------------------------------------- D4


async def _connected(
    *, reauth: bool = False, request_timeout_s: float = 5.0, kernel: E27Kernel | None = None
) -> tuple[Elke27Client, _Clock]:
    clock = _Clock()
    config = ClientConfig(reauth_on_reconnect=reauth, request_timeout_s=request_timeout_s)
    client = Elke27Client(config, kernel=kernel, now_monotonic=clock)
    await client.async_connect(HOST, 2101, KEYS)
    return client, clock


async def _authenticate(client: Elke27Client) -> bool:
    result = await client.async_execute("control_authenticate", pin=DUMMY_PIN)
    return result.ok


@pytest.mark.asyncio
async def test_raw_request_emits_no_outbound_debug_log(
    panel: _FakePanel, caplog: pytest.LogCaptureFixture
) -> None:
    kernel = E27Kernel()
    kernel.state.areas[1] = AreaState(area_id=1, arm_state="DISARMED")
    client = Elke27Client(
        ClientConfig(request_timeout_s=5.0),
        kernel=kernel,
        enable_raw_passthrough=True,
    )
    await client.async_connect(HOST, 2101, KEYS)
    assert await client.wait_ready(2.0)
    await _settle()
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    attribs = dict(SYSTEM_GET_ATTRIBS_DUMMY)
    await client.async_raw_request(
        {"system": {"set_attribs": attribs}},
        allow_installer=True,
    )
    assert not [r for r in caplog.records if "Outbound request" in r.getMessage()]
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_outbound_debug_log_redacts_system_attribs_on_execute(
    panel: _FakePanel, caplog: pytest.LogCaptureFixture
) -> None:
    kernel = E27Kernel()
    kernel.state.areas[1] = AreaState(area_id=1, arm_state="DISARMED")
    client = Elke27Client(ClientConfig(request_timeout_s=5.0), kernel=kernel)
    await client.async_connect(HOST, 2101, KEYS)
    assert await client.wait_ready(2.0)
    await _settle()
    assert await _authenticate(client)
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    attribs = dict(SYSTEM_GET_ATTRIBS_DUMMY)
    result = await client.async_execute("system_set_attribs", pin=DUMMY_PIN, **attribs)
    assert result.ok
    outbound = [
        r
        for r in caplog.records
        if "Outbound request" in r.getMessage() and "system.set_attribs" in r.getMessage()
    ]
    assert outbound
    log_text = outbound[0].getMessage()
    assert str(attribs["cloud_pw"]) not in log_text
    assert str(attribs["access"]) not in log_text
    assert str(attribs["long"]) not in log_text
    assert str(attribs["relay_pw"]) not in log_text
    assert "***" in log_text
    assert "password_required" in log_text
    assert '"password_required":false' in log_text
    await client.async_disconnect()


async def _drop_and_reconnect(
    client: Elke27Client, panel: _FakePanel, clock: _Clock, *, outage_s: float = 1000.0
) -> None:
    """Link loss, then a reconnect ``outage_s`` seconds later."""
    panel.drop_link()
    clock.offset += outage_s
    await client.async_connect(HOST, 2101, KEYS)


def _reauth_logs(caplog: pytest.LogCaptureFixture, level: int = logging.WARNING) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == level and "Re-authentication" in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_failed_auth_is_not_cached_or_resent(panel: _FakePanel) -> None:
    client, clock = await _connected(reauth=True)
    panel.auth = "refuse"
    assert await _authenticate(client) is False
    assert client.authenticated is False
    panel.auth = "accept"
    await _drop_and_reconnect(client, panel, clock)
    await _settle()
    assert panel.auth_requests() == []
    assert len(_pin_messages(panel.wire())) == 1  # only the refused authenticate
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_disconnect_clears_cached_pin(panel: _FakePanel) -> None:
    client, _ = await _connected(reauth=True)
    assert await _authenticate(client) is True
    assert client.authenticated is True
    await client.async_disconnect()
    assert client.authenticated is False
    # A new connect after a deliberate disconnect sends no authenticate.
    await client.async_connect(HOST, 2101, KEYS)
    await _settle()
    assert panel.auth_requests() == []
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_default_reconnect_sends_no_authenticate(panel: _FakePanel) -> None:
    client, clock = await _connected()
    assert await _authenticate(client) is True
    await _drop_and_reconnect(client, panel, clock)
    await _settle()
    assert panel.auth_requests() == []
    assert len(_pin_messages(panel.wire())) == 1
    assert client.authenticated is False
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_opt_in_reconnect_resends_pin_exactly_once_per_acceptance(
    panel: _FakePanel,
) -> None:
    client, clock = await _connected(reauth=True)
    assert await _authenticate(client) is True
    await _drop_and_reconnect(client, panel, clock)
    await _until(lambda: client.authenticated)
    assert panel.auth_requests() == [
        {
            "seq": panel.auth_requests()[0]["seq"],
            "session_id": 12,
            "authenticate": {"pin": DUMMY_PIN},
        }
    ]
    # Only the two authenticates carry the PIN: the CSM refresh never does.
    assert _pin_messages(panel.wire()) == [
        m for s in panel.sessions for m in panel.auth_requests(s)
    ]
    await client.async_disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("refuse", "Re-authentication after reconnect refused (error_code=11008); not resending"),
        (
            "silent",
            "Re-authentication after reconnect got no reply or an error; "
            "treated as refused; not resending",
        ),
    ],
)
async def test_opt_in_reauth_refused_or_unanswered_is_final(
    panel: _FakePanel, outcome: str, expected: str, caplog: pytest.LogCaptureFixture
) -> None:
    client, clock = await _connected(reauth=True, request_timeout_s=0.1)
    assert await _authenticate(client) is True
    panel.auth = outcome
    caplog.set_level(logging.DEBUG)
    await _drop_and_reconnect(client, panel, clock)
    await _until(lambda: bool(_reauth_logs(caplog)))
    assert len(panel.auth_requests()) == 1
    assert _reauth_logs(caplog) == [expected]
    assert str(DUMMY_PIN) not in caplog.text
    assert client.authenticated is False
    # Never re-sent: a later reconnect sends nothing.
    panel.auth = "accept"
    await _drop_and_reconnect(client, panel, clock)
    await _settle()
    assert panel.auth_requests() == []
    assert len(_reauth_logs(caplog)) == 1
    await client.async_disconnect()


class _Bug(Exception):
    """An unexpected (non-client) exception: a bug, not a refusal."""


@pytest.mark.asyncio
async def test_opt_in_reauth_unexpected_error_propagates_as_a_bug(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    kernel = E27Kernel()
    client, clock = await _connected(reauth=True, kernel=kernel)
    assert await _authenticate(client) is True
    real_send = kernel.send_request_with_seq

    def _send(seq: int, domain: str, name: str, *args: Any, **kwargs: Any) -> Any:
        if domain == "authenticate":
            raise _Bug("unexpected")
        return real_send(seq, domain, name, *args, **kwargs)

    monkeypatch.setattr(kernel, "send_request_with_seq", _send)
    caplog.set_level(logging.DEBUG)
    await _drop_and_reconnect(client, panel, clock)
    await _until(lambda: bool(_reauth_logs(caplog, logging.ERROR)))
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert [r.getMessage() for r in errors] == ["Re-authentication after reconnect raised"]
    assert errors[0].exc_info is not None and errors[0].exc_info[0] is _Bug
    assert _reauth_logs(caplog) == []  # not reported as a refusal
    assert client.authenticated is False
    assert str(DUMMY_PIN) not in caplog.text
    await client.async_disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("outage_s", [1.0, 600.0, 601.0])
async def test_opt_in_reauth_fires_on_every_reconnect(panel: _FakePanel, outage_s: float) -> None:
    client, clock = await _connected(reauth=True)
    assert await _authenticate(client) is True
    await _drop_and_reconnect(client, panel, clock, outage_s=outage_s)
    await _until(lambda: client.authenticated)
    assert len(panel.auth_requests()) == 1
    # Whatever the outage (the 600 s window only decides the CSM refresh), the
    # PIN goes out in the two authenticates only.
    await _settle()
    assert len(_pin_messages(panel.wire())) == 2
    await client.async_disconnect()


_UnexpectedSendCall = Callable[[Elke27Client], Awaitable[object]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("domain", "call"),
    [
        pytest.param(
            "authenticate",
            lambda c: c.async_execute("control_authenticate", pin=DUMMY_PIN),
            id="authenticate",
        ),
        pytest.param("system", lambda c: c.async_execute("system_get_trouble"), id="execute"),
        pytest.param(
            "area",
            lambda c: c.async_execute("area_get_status", area_id=1),
            id="execute-publication",
        ),
        pytest.param("area", lambda c: c.async_execute("area_get_configured"), id="paged"),
        pytest.param(
            "system",
            lambda c: c.async_raw_request({"system": {"get_trouble": {}}}, allow_installer=True),
            id="raw",
        ),
    ],
)
async def test_unexpected_send_error_leaves_no_unretrieved_future_after_close(
    panel: _FakePanel,
    monkeypatch: pytest.MonkeyPatch,
    domain: str,
    call: _UnexpectedSendCall,
) -> None:
    kernel = E27Kernel()
    kernel.state.areas[1] = AreaState(area_id=1, arm_state="DISARMED")
    client = Elke27Client(
        ClientConfig(request_timeout_s=5.0), kernel=kernel, enable_raw_passthrough=True
    )
    await client.async_connect(HOST, 2101, KEYS)
    assert await client.wait_ready(2.0)
    await _settle()
    real_send = kernel.send_request_with_seq

    def _send(seq: int, send_domain: str, name: str, *args: Any, **kwargs: Any) -> Any:
        if send_domain == domain:
            raise _Bug("unexpected")
        return real_send(seq, send_domain, name, *args, **kwargs)

    monkeypatch.setattr(kernel, "send_request_with_seq", _send)
    loop = asyncio.get_running_loop()
    contexts: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: contexts.append(context))
    try:
        with pytest.raises(_Bug):
            await call(client)
        await client.async_disconnect()
        await _settle()
        gc.collect()
        await _settle()
        gc.collect()
    finally:
        loop.set_exception_handler(None)
    assert [str(c.get("message")) for c in contexts] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["async_disconnect", "close", "link_drop"])
async def test_inflight_reauth_never_restores_pin(
    panel: _FakePanel, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    client, clock = await _connected(reauth=True)
    assert await _authenticate(client) is True
    panel.auth = "hold"
    caplog.set_level(logging.DEBUG)
    await _drop_and_reconnect(client, panel, clock)
    await _until(lambda: bool(panel.held))

    if how == "async_disconnect":
        await client.async_disconnect()
    elif how == "close":
        await client.close()
    else:
        panel.drop_link()

    panel.release_held()  # the panel accepts, too late
    await _settle()
    assert client.authenticated is False
    link_drop_warnings = [m for m in _reauth_logs(caplog) if "cancelled by a link drop" in m]
    assert len(link_drop_warnings) == (1 if how == "link_drop" else 0)
    assert str(DUMMY_PIN) not in caplog.text
    if how == "close":
        return
    # The PIN was not restored: the next connect sends no authenticate.
    panel.auth = "accept"
    await client.async_connect(HOST, 2101, KEYS)
    await _settle()
    assert panel.auth_requests() == []
    assert client.authenticated is False
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_old_link_drop_after_reconnect_keeps_the_new_sessions_reauth(
    panel: _FakePanel, caplog: pytest.LogCaptureFixture
) -> None:
    client, clock = await _connected(reauth=True)
    assert await _authenticate(client) is True
    old = panel.session
    panel.auth = "hold"
    await _drop_and_reconnect(client, panel, clock)
    await _until(lambda: bool(panel.held))
    old.on_disconnected(session_mod.SessionIOError("late drop on the old link"))
    panel.release_held()
    await _until(lambda: client.authenticated)
    assert [m for m in _reauth_logs(caplog) if "cancelled by a link drop" in m] == []
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_replacing_a_live_session_reports_its_close_before_the_new_connect(
    panel: _FakePanel,
) -> None:
    kernel = E27Kernel()
    client = Elke27Client(kernel=kernel)
    seen: list[tuple[bool, str | None]] = []

    def _record(evt: Any) -> None:
        seen.append((evt.connected, evt.reason))

    kernel.subscribe(_record, kinds=[ConnectionStateChanged.KIND])
    await client.async_connect(HOST, 2101, KEYS)
    first = panel.session
    await client.async_connect(HOST, 2101, KEYS)
    assert first.state is session_mod.SessionState.DISCONNECTED
    assert seen == [(True, None), (False, "closed"), (True, None)]
    await client.async_disconnect()


def _auth_success_then_link_drop_reply(panel: _FakePanel, real_reply: Any) -> Any:
    def _race_reply(session: _FakeSession, msg: dict[str, Any]) -> None:
        if not _outbound_is_authenticate(msg):
            real_reply(session, msg)
            return
        loop = asyncio.get_running_loop()
        reply = _panel_auth_reply(msg, error_code=0)
        loop.call_soon(session.on_message, reply)
        loop.call_soon(panel.drop_link)

    return _race_reply


def _hold_authenticate_reply(panel: _FakePanel, real_reply: Any, *, error_code: int) -> Any:
    def _hold_reply(session: _FakeSession, msg: dict[str, Any]) -> None:
        if not _outbound_is_authenticate(msg):
            real_reply(session, msg)
            return
        panel.held.append((session, _panel_auth_reply(msg, error_code=error_code)))

    return _hold_reply


async def _reconnect_expecting_no_authenticate(
    client: Elke27Client, panel: _FakePanel, clock: _Clock
) -> None:
    await _drop_and_reconnect(client, panel, clock)
    assert await client.wait_ready(2.0)
    await _until(lambda: panel.auth_requests() == [])


class _LoopHopRunSpies:
    __slots__ = (
        "wait_timeouts",
        "lost_cancel",
        "timed_wait_entered",
        "first_wait",
        "progress",
        "new_finished",
    )

    def __init__(
        self,
        *,
        wait_timeouts: list[float | None],
        lost_cancel: threading.Event,
        timed_wait_entered: threading.Event,
        first_wait: threading.Event,
        progress: threading.Event,
        new_finished: Callable[[], threading.Event],
    ) -> None:
        self.wait_timeouts = wait_timeouts
        self.lost_cancel = lost_cancel
        self.timed_wait_entered = timed_wait_entered
        self.first_wait = first_wait
        self.progress = progress
        self.new_finished = new_finished


def _install_loop_hop_run_spies() -> _LoopHopRunSpies:
    real_event = loop_bridge_mod.threading.Event
    wait_timeouts: list[float | None] = []
    lost_cancel = threading.Event()
    timed_wait_entered = threading.Event()
    first_wait = threading.Event()
    progress = threading.Event()

    class _FinishedEvent(real_event):
        def wait(self, timeout: float | None = None) -> bool:
            wait_timeouts.append(timeout)
            if not first_wait.is_set():
                first_wait.set()
            if timeout is not None:
                timed_wait_entered.set()
            if len(wait_timeouts) >= 2 and timeout is None:
                lost_cancel.set()
                progress.set()
            return super().wait(timeout)

    def _finished_factory() -> threading.Event:
        return _FinishedEvent()

    return _LoopHopRunSpies(
        wait_timeouts=wait_timeouts,
        lost_cancel=lost_cancel,
        timed_wait_entered=timed_wait_entered,
        first_wait=first_wait,
        progress=progress,
        new_finished=_finished_factory,
    )


def _wait_timed_hop_wait_entered(hop_spies: _LoopHopRunSpies, *, bound_s: float = 5.0) -> None:
    if not hop_spies.timed_wait_entered.wait(timeout=bound_s):
        pytest.fail("timed finished.wait not entered")


def _assert_recorded_hop_wait_timeout_s(
    hop_spies: _LoopHopRunSpies, timeout_s: float, *, bound_s: float = 5.0
) -> None:
    if not hop_spies.first_wait.wait(timeout=bound_s):
        pytest.fail("first finished.wait not entered")
    assert hop_spies.wait_timeouts[0] == timeout_s


def _wait_lost_cancel_before_return(
    hop_spies: _LoopHopRunSpies,
    hop_returned: threading.Event,
    *,
    bound_s: float = 5.0,
) -> None:
    def _watch_hop_returned() -> None:
        if hop_returned.wait(timeout=bound_s):
            hop_spies.progress.set()

    threading.Thread(target=_watch_hop_returned, daemon=True).start()
    if not hop_spies.progress.wait(timeout=bound_s):
        pytest.fail("neither cancel-loss wait nor hop return observed")
    if hop_returned.is_set() and not hop_spies.lost_cancel.is_set():
        pytest.fail("hop returned before cancel-loss wait")
    if not hop_spies.lost_cancel.is_set():
        pytest.fail("cancel-loss wait not observed")


async def _await_timed_hop_wait_entered(
    hop_spies: _LoopHopRunSpies, *, bound_s: float = 5.0
) -> None:
    await asyncio.to_thread(lambda: _wait_timed_hop_wait_entered(hop_spies, bound_s=bound_s))


async def _await_lost_cancel_before_return(
    hop_spies: _LoopHopRunSpies,
    hop_returned: threading.Event,
    *,
    bound_s: float = 5.0,
) -> None:
    await asyncio.to_thread(
        lambda: _wait_lost_cancel_before_return(hop_spies, hop_returned, bound_s=bound_s)
    )


def _bounded_run_on_loop(
    loop: asyncio.AbstractEventLoop,
    fn: Callable[[], Any],
    *,
    timeout_s: float,
    real_run: Callable[..., Any],
    join_timeout_s: float = 5.0,
    schedule: Callable[[Callable[[], None]], None] | None = None,
    new_finished: Callable[[], threading.Event] | None = None,
) -> Any:
    hop_out: list[Any] = []
    hop_err: list[LoopHopTimeout | LoopHopClosed | ValueError | RuntimeError] = []

    def _hop_worker() -> None:
        try:
            hop_out.append(
                real_run(
                    loop,
                    fn,
                    timeout_s=timeout_s,
                    schedule=schedule,
                    new_finished=new_finished,
                )
            )
        except (LoopHopTimeout, LoopHopClosed, ValueError, RuntimeError) as exc:
            hop_err.append(exc)

    worker = threading.Thread(target=_hop_worker, daemon=True)
    worker.start()
    worker.join(timeout=join_timeout_s)
    if worker.is_alive():
        pytest.fail("hop worker did not finish")
    if hop_err:
        raise hop_err[0]
    if hop_out:
        return hop_out[0]
    pytest.fail("hop worker finished without result")


class _BoundedSyncCaller:
    __slots__ = ("_errors", "_results", "_thread")

    def __init__(self, fn: Callable[[], Any]) -> None:
        self._results: list[Any] = []
        self._errors: list[BaseException] = []
        self._thread = threading.Thread(target=self._run, args=(fn,), daemon=True)

    def _run(self, fn: Callable[[], Any]) -> None:
        try:
            self._results.append(fn())
        except BaseException as exc:
            self._errors.append(exc)
            raise

    def start(self) -> None:
        self._thread.start()

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def wait_result(self, timeout_s: float) -> Any:
        self._thread.join(timeout=timeout_s)
        if self._thread.is_alive():
            pytest.fail("sync caller did not finish")
        if self._errors:
            raise self._errors[0]
        return self._results[0]


def _start_bounded_sync_caller(fn: Callable[[], Any]) -> _BoundedSyncCaller:
    caller = _BoundedSyncCaller(fn)
    caller.start()
    return caller


async def _join_bounded_sync_caller(
    caller: _BoundedSyncCaller,
    *,
    join_timeout_s: float = 5.0,
) -> Any:
    return await asyncio.to_thread(caller.wait_result, join_timeout_s)


async def _release_held_loop_hop_invoke(
    loop: asyncio.AbstractEventLoop,
    held_invoke: list[Callable[[], None]],
    sync_caller: _BoundedSyncCaller,
) -> None:
    if held_invoke:
        loop.call_soon_threadsafe(held_invoke[0])
    if sync_caller.is_alive():
        await asyncio.to_thread(sync_caller.wait_result, 5.0)


class _AuthOpaqueWaiter:
    __slots__ = ("timeouts", "_payload", "_ready")

    def __init__(self) -> None:
        self.timeouts: list[float] = []
        self._payload: dict[str, object] | None = None
        self._ready = threading.Event()

    def set_result(self, payload: dict[str, object]) -> None:
        self._payload = payload
        self._ready.set()

    def result(self, timeout: float | None = None) -> dict[str, object]:
        if timeout is not None:
            self.timeouts.append(timeout)
        if not self._ready.wait(timeout=timeout):
            raise concurrent.futures.TimeoutError()
        if self._payload is None:
            raise concurrent.futures.TimeoutError()
        return self._payload


@pytest.mark.asyncio
async def test_async_authenticate_epoch_guard_on_stale_success(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, clock = await _connected(reauth=True)
    real_reply = panel.reply
    monkeypatch.setattr(panel, "reply", _auth_success_then_link_drop_reply(panel, real_reply))
    result = await client.async_execute("control_authenticate", pin=DUMMY_PIN)
    assert not result.ok
    assert isinstance(result.error, Elke27DisconnectedError)
    assert client.authenticated is False
    await _reconnect_expecting_no_authenticate(client, panel, clock)
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_sync_authenticate_epoch_guard_on_stale_success(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client, clock = await _connected(reauth=True)
    panel.auth = "silent"
    loop = asyncio.get_running_loop()
    waiter: concurrent.futures.Future[dict[str, object]] = concurrent.futures.Future()
    caplog.set_level(logging.WARNING)

    def _sync_auth() -> Any:
        return client.request(
            ("control", "authenticate"),
            pin=DUMMY_PIN,
            opaque=waiter,
        )

    sync_caller = _start_bounded_sync_caller(_sync_auth)
    await _until(lambda: any(_outbound_is_authenticate(m) for m in panel.wire()))
    loop.call_soon(panel.drop_link)
    await _until(
        lambda: any(
            "Panel connection lost" in r.getMessage()
            for r in caplog.records
            if r.levelno >= logging.WARNING
        )
    )
    waiter.set_result({"success": True, "error_code": 0})
    result = await _join_bounded_sync_caller(sync_caller)
    assert not result.ok
    assert isinstance(result.error, Elke27DisconnectedError)
    assert client.authenticated is False
    await _reconnect_expecting_no_authenticate(client, panel, clock)
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_async_stale_auth_failure_leaves_new_session_pin(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, clock = await _connected(reauth=True)
    assert await _authenticate(client) is True
    real_reply = panel.reply
    monkeypatch.setattr(
        panel, "reply", _hold_authenticate_reply(panel, real_reply, error_code=11008)
    )
    stale = asyncio.create_task(client.async_execute("control_authenticate", pin=DUMMY_PIN))
    await _until(lambda: bool(panel.held))
    await _drop_and_reconnect(client, panel, clock)
    monkeypatch.setattr(panel, "reply", real_reply)
    stale_result = await asyncio.wait_for(stale, timeout=5.0)
    assert not stale_result.ok
    assert isinstance(stale_result.error, Elke27DisconnectedError)
    assert await client.wait_ready(2.0)
    await _until(lambda: client.authenticated)
    assert len(panel.auth_requests()) == 1
    await _drop_and_reconnect(client, panel, clock)
    await _until(lambda: client.authenticated)
    assert len(panel.auth_requests()) == 1
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_sync_stale_auth_failure_leaves_new_session_pin(panel: _FakePanel) -> None:
    client, clock = await _connected(reauth=True)
    panel.auth = "silent"
    waiter: concurrent.futures.Future[dict[str, object]] = concurrent.futures.Future()

    def _sync_auth() -> Any:
        return client.request(
            ("control", "authenticate"),
            pin=DUMMY_PIN,
            opaque=waiter,
        )

    sync_caller = _start_bounded_sync_caller(_sync_auth)
    await _until(lambda: any(_outbound_is_authenticate(m) for m in panel.wire()))
    await _drop_and_reconnect(client, panel, clock)
    assert await client.wait_ready(2.0)
    panel.auth = "accept"
    assert await _authenticate(client) is True
    waiter.set_result({"success": False, "error_code": 11008})
    stale_result = await _join_bounded_sync_caller(sync_caller)
    assert not stale_result.ok
    assert isinstance(stale_result.error, Elke27DisconnectedError)
    assert client.authenticated is True
    await _drop_and_reconnect(client, panel, clock)
    await _until(lambda: client.authenticated)
    assert len(panel.auth_requests()) == 1
    await client.async_disconnect()


def test_run_on_loop_first_wait_records_timeout_s() -> None:
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()
    hop_timeout_s = 0.05
    hop_spies = _install_loop_hop_run_spies()
    held_invoke: list[Callable[[], None]] = []

    def _hold_schedule(callback: Callable[[], None]) -> None:
        if held_invoke:
            return
        held_invoke.append(callback)

    fn_ran = threading.Event()
    outcomes: list[int | LoopHopTimeout] = []

    def _fn() -> int:
        fn_ran.set()
        return 1

    def _worker() -> None:
        try:
            outcomes.append(
                loop_bridge_mod.run_on_loop(
                    loop,
                    _fn,
                    timeout_s=hop_timeout_s,
                    schedule=_hold_schedule,
                    new_finished=hop_spies.new_finished,
                )
            )
        except LoopHopTimeout as exc:
            outcomes.append(exc)

    worker = threading.Thread(target=_worker, daemon=True)
    try:
        worker.start()
        _assert_recorded_hop_wait_timeout_s(hop_spies, hop_timeout_s)
        worker.join(timeout=5.0)
        assert not worker.is_alive()
        assert len(outcomes) == 1
        assert isinstance(outcomes[0], LoopHopTimeout)
        assert not fn_ran.is_set()
    finally:
        if worker.is_alive():
            worker.join(timeout=1.0)
        if held_invoke:
            loop.call_soon_threadsafe(held_invoke[0])
        loop.call_soon_threadsafe(loop.stop)
        runner.join(timeout=5.0)
        with contextlib.suppress(RuntimeError):
            loop.close()


def test_run_on_loop_raises_loop_hop_closed_when_schedule_fails() -> None:
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()

    def _closed_schedule(_callback: Callable[[], None]) -> None:
        raise RuntimeError("Event loop is closed")

    closed_errors: list[LoopHopClosed] = []

    def _worker() -> None:
        try:
            loop_bridge_mod.run_on_loop(
                loop,
                lambda: 1,
                timeout_s=0.05,
                schedule=_closed_schedule,
            )
        except LoopHopClosed as exc:
            closed_errors.append(exc)

    worker = threading.Thread(target=_worker, daemon=True)
    try:
        worker.start()
        worker.join(timeout=5.0)
        assert len(closed_errors) == 1
        assert type(closed_errors[0]) is LoopHopClosed
    finally:
        if worker.is_alive():
            worker.join(timeout=1.0)
        loop.call_soon_threadsafe(loop.stop)
        runner.join(timeout=5.0)
        with contextlib.suppress(RuntimeError):
            loop.close()


@pytest.mark.asyncio
async def test_client_event_loop_hop_skips_when_event_loop_not_running(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    kernel_loop = asyncio.new_event_loop()
    kernel_runner = threading.Thread(target=kernel_loop.run_forever, daemon=True)
    kernel_runner.start()
    connect_future = asyncio.run_coroutine_threadsafe(
        _connected(reauth=True, request_timeout_s=1.0), kernel_loop
    )
    client, _ = connect_future.result(timeout=5.0)
    panel.auth = "silent"
    waiter: concurrent.futures.Future[dict[str, object]] = concurrent.futures.Future()
    hop_used = threading.Event()
    real_hop = loop_bridge_mod.run_on_loop

    def _watch_hop(
        hop_loop: asyncio.AbstractEventLoop,
        fn: Callable[[], Any],
        /,
        **kwargs: Any,
    ) -> Any:
        hop_used.set()
        return real_hop(hop_loop, fn, **kwargs)

    monkeypatch.setattr(loop_bridge_mod, "run_on_loop", _watch_hop)
    monkeypatch.setattr(client_mod, "run_on_loop", _watch_hop)

    def _sync_auth() -> Any:
        return client.request(
            ("control", "authenticate"),
            pin=DUMMY_PIN,
            opaque=waiter,
        )

    sync_caller = _start_bounded_sync_caller(_sync_auth)
    try:
        await _until(lambda: any(_outbound_is_authenticate(m) for m in panel.wire()), timeout_s=5.0)
        stop_done = threading.Event()

        def _stop_client_loop() -> None:
            kernel_loop.stop()
            stop_done.set()

        kernel_loop.call_soon_threadsafe(_stop_client_loop)
        assert await asyncio.to_thread(stop_done.wait, 5.0)
        kernel_runner.join(timeout=5.0)
        waiter.set_result({"success": True, "error_code": 0})
        result = await _join_bounded_sync_caller(sync_caller)
        assert not hop_used.is_set()
        assert result.ok
        assert client.authenticated is True
    finally:
        if not kernel_loop.is_closed():
            if not kernel_loop.is_running():
                kernel_runner = threading.Thread(target=kernel_loop.run_forever, daemon=True)
                kernel_runner.start()
            disconnect_future = asyncio.run_coroutine_threadsafe(
                client.async_disconnect(), kernel_loop
            )
            disconnect_future.result(timeout=5.0)
            kernel_loop.call_soon_threadsafe(kernel_loop.stop)
            kernel_runner.join(timeout=5.0)
            kernel_loop.close()


@pytest.mark.asyncio
async def test_sync_authenticate_auth_wait_uses_request_timeout_s(panel: _FakePanel) -> None:
    wait_timeout_s = 2.25
    client, _ = await _connected(reauth=True, request_timeout_s=wait_timeout_s)
    panel.auth = "silent"
    auth_waiter = _AuthOpaqueWaiter()

    def _sync_auth() -> Any:
        return client.request(
            ("control", "authenticate"),
            pin=DUMMY_PIN,
            opaque=auth_waiter,
        )

    sync_caller = _start_bounded_sync_caller(_sync_auth)
    await _until(lambda: any(_outbound_is_authenticate(m) for m in panel.wire()))
    auth_waiter.set_result({"success": True, "error_code": 0})
    result = await _join_bounded_sync_caller(sync_caller)
    assert result.ok
    assert auth_waiter.timeouts == [wait_timeout_s]
    await client.async_disconnect()


def test_run_on_loop_finalize_wins_race() -> None:
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()
    hop_timeout_s = 0.05
    fn_started = threading.Event()
    fn_release = threading.Event()
    hop_returned = threading.Event()
    hop_spies = _install_loop_hop_run_spies()

    def _fn() -> int:
        fn_started.set()
        fn_release.wait()
        return 11

    worker_result: list[int] = []

    def _worker() -> None:
        try:
            worker_result.append(
                loop_bridge_mod.run_on_loop(
                    loop,
                    _fn,
                    timeout_s=hop_timeout_s,
                    new_finished=hop_spies.new_finished,
                )
            )
        finally:
            hop_returned.set()

    worker = threading.Thread(target=_worker, daemon=True)
    try:
        worker.start()
        assert fn_started.wait(timeout=5.0)
        _wait_timed_hop_wait_entered(hop_spies)
        _assert_recorded_hop_wait_timeout_s(hop_spies, hop_timeout_s)
        _wait_lost_cancel_before_return(hop_spies, hop_returned)
        assert not hop_returned.is_set()
        assert hop_spies.wait_timeouts[1] is None
        assert worker.is_alive()
        assert not worker_result
        fn_release.set()
        worker.join(timeout=5.0)
        assert hop_returned.is_set()
        assert worker_result == [11]
    finally:
        fn_release.set()
        if worker.is_alive():
            worker.join(timeout=1.0)
        loop.call_soon_threadsafe(loop.stop)
        runner.join(timeout=5.0)
        with contextlib.suppress(RuntimeError):
            loop.close()


@pytest.mark.asyncio
async def test_sync_authenticate_loop_hop_closed_returns_result(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = await _connected(reauth=True, request_timeout_s=0.2)
    waiter: concurrent.futures.Future[dict[str, object]] = concurrent.futures.Future()
    panel.auth = "silent"
    closed_errors: list[RuntimeError] = []
    real_hop = loop_bridge_mod.run_on_loop
    loop = asyncio.get_running_loop()

    def _closed_schedule(_callback: Callable[[], None]) -> None:
        err = RuntimeError("Event loop is closed")
        closed_errors.append(err)
        raise err

    def _closed_hop(
        loop: asyncio.AbstractEventLoop,
        fn: Callable[[], Any],
        /,
        *,
        timeout_s: float,
        schedule: Callable[[Callable[[], None]], None] | None = None,
    ) -> Any:
        del schedule
        return real_hop(loop, fn, timeout_s=timeout_s, schedule=_closed_schedule)

    monkeypatch.setattr(loop_bridge_mod, "run_on_loop", _closed_hop)
    monkeypatch.setattr(client_mod, "run_on_loop", _closed_hop)

    def _sync_auth() -> Any:
        return client.request(("control", "authenticate"), pin=DUMMY_PIN, opaque=waiter)

    sync_caller = _start_bounded_sync_caller(_sync_auth)
    try:
        await _until(lambda: any(_outbound_is_authenticate(m) for m in panel.wire()))
        waiter.set_result({"success": True, "error_code": 0})
        result = await _join_bounded_sync_caller(sync_caller)
        assert closed_errors
        assert not result.ok
        assert isinstance(result.error, Elke27DisconnectedError)
        assert client.authenticated is False
    finally:
        await _release_held_loop_hop_invoke(loop, [], sync_caller)
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_sync_authenticate_loop_hop_timeout_does_not_cache_pin(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, clock = await _connected(reauth=True, request_timeout_s=5.0)
    panel.auth = "silent"
    waiter: concurrent.futures.Future[dict[str, object]] = concurrent.futures.Future()
    hop_armed = threading.Event()
    hop_timeout_s = 0.05
    real_hop = loop_bridge_mod.run_on_loop

    loop = asyncio.get_running_loop()
    held_invoke: list[Callable[[], None]] = []

    def _hold_schedule(callback: Callable[[], None]) -> None:
        if held_invoke:
            return
        hop_armed.set()
        held_invoke.append(callback)

    def _force_hop_with_hold(
        loop: asyncio.AbstractEventLoop,
        fn: Callable[[], Any],
        /,
        *,
        timeout_s: float,
        schedule: Callable[[Callable[[], None]], None] | None = None,
    ) -> Any:
        del schedule
        return real_hop(loop, fn, timeout_s=hop_timeout_s, schedule=_hold_schedule)

    monkeypatch.setattr(loop_bridge_mod, "run_on_loop", _force_hop_with_hold)
    monkeypatch.setattr(client_mod, "run_on_loop", _force_hop_with_hold)

    def _sync_auth() -> Any:
        return client.request(
            ("control", "authenticate"),
            pin=DUMMY_PIN,
            opaque=waiter,
        )

    sync_caller = _start_bounded_sync_caller(_sync_auth)
    try:
        await _until(lambda: any(_outbound_is_authenticate(m) for m in panel.wire()))
        waiter.set_result({"success": True, "error_code": 0})
        result = await _join_bounded_sync_caller(sync_caller)
        assert len(held_invoke) == 1
        assert hop_armed.is_set()
        assert not result.ok
        assert isinstance(result.error, Elke27DisconnectedError)
        assert client.authenticated is False
        await _reconnect_expecting_no_authenticate(client, panel, clock)
    finally:
        await _release_held_loop_hop_invoke(loop, held_invoke, sync_caller)
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_sync_authenticate_loop_hop_gate_cancel_before_fn(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, clock = await _connected(reauth=True, request_timeout_s=5.0)
    panel.auth = "silent"
    waiter: concurrent.futures.Future[dict[str, object]] = concurrent.futures.Future()
    hop_abandoned = threading.Event()
    hop_timeout_s = 0.05
    real_run = loop_bridge_mod.run_on_loop
    loop = asyncio.get_running_loop()
    held_invoke: list[Callable[[], None]] = []

    def _hold_schedule(callback: Callable[[], None]) -> None:
        if held_invoke:
            return
        held_invoke.append(callback)

    def _observed_hop(
        loop: asyncio.AbstractEventLoop,
        fn: Callable[[], Any],
        /,
        *,
        timeout_s: float,
        schedule: Callable[[Callable[[], None]], None] | None = None,
    ) -> Any:
        del schedule
        try:
            return real_run(
                loop,
                fn,
                timeout_s=hop_timeout_s,
                schedule=_hold_schedule,
            )
        except LoopHopTimeout:
            hop_abandoned.set()
            raise

    monkeypatch.setattr(loop_bridge_mod, "run_on_loop", _observed_hop)
    monkeypatch.setattr(client_mod, "run_on_loop", _observed_hop)

    def _sync_auth() -> Any:
        return client.request(
            ("control", "authenticate"),
            pin=DUMMY_PIN,
            opaque=waiter,
        )

    sync_caller = _start_bounded_sync_caller(_sync_auth)
    try:
        await _until(lambda: any(_outbound_is_authenticate(m) for m in panel.wire()))
        waiter.set_result({"success": True, "error_code": 0})
        result = await _join_bounded_sync_caller(sync_caller)
        assert held_invoke
        assert hop_abandoned.is_set()
        assert not result.ok
        assert isinstance(result.error, Elke27DisconnectedError)
        assert client.authenticated is False
        await _reconnect_expecting_no_authenticate(client, panel, clock)
    finally:
        await _release_held_loop_hop_invoke(loop, held_invoke, sync_caller)
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_sync_authenticate_loop_hop_caller_cancel_fn_never_runs(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, clock = await _connected(reauth=True, request_timeout_s=5.0)
    panel.auth = "silent"
    waiter: concurrent.futures.Future[dict[str, object]] = concurrent.futures.Future()
    hop_timeout_s = 0.05
    fn_ran = threading.Event()
    real_run = loop_bridge_mod.run_on_loop
    loop = asyncio.get_running_loop()
    held_invoke: list[Callable[[], None]] = []

    def _hold_schedule(callback: Callable[[], None]) -> None:
        if held_invoke:
            return
        held_invoke.append(callback)

    def _tracked_run(
        loop: asyncio.AbstractEventLoop,
        fn: Callable[[], Any],
        /,
        *,
        timeout_s: float,
        schedule: Callable[[Callable[[], None]], None] | None = None,
    ) -> Any:
        del schedule

        def _wrapped() -> Any:
            fn_ran.set()
            return fn()

        return real_run(
            loop,
            _wrapped,
            timeout_s=hop_timeout_s,
            schedule=_hold_schedule,
        )

    monkeypatch.setattr(loop_bridge_mod, "run_on_loop", _tracked_run)
    monkeypatch.setattr(client_mod, "run_on_loop", _tracked_run)

    def _sync_auth() -> Any:
        return client.request(
            ("control", "authenticate"),
            pin=DUMMY_PIN,
            opaque=waiter,
        )

    sync_caller = _start_bounded_sync_caller(_sync_auth)
    try:
        await _until(lambda: any(_outbound_is_authenticate(m) for m in panel.wire()))
        waiter.set_result({"success": True, "error_code": 0})
        result = await _join_bounded_sync_caller(sync_caller)
        assert held_invoke
        assert not fn_ran.is_set()
        assert not result.ok
        assert isinstance(result.error, Elke27DisconnectedError)
        assert client.authenticated is False
        assert len(held_invoke) == 1
        sentinel = threading.Event()
        loop.call_soon_threadsafe(held_invoke.pop())
        loop.call_soon_threadsafe(sentinel.set)
        await asyncio.to_thread(sentinel.wait, 5.0)
        assert not fn_ran.is_set()
        await _reconnect_expecting_no_authenticate(client, panel, clock)
    finally:
        await _release_held_loop_hop_invoke(loop, held_invoke, sync_caller)
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_sync_authenticate_loop_hop_finalize_wins_race(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    kernel_loop = asyncio.new_event_loop()
    kernel_runner = threading.Thread(target=kernel_loop.run_forever, daemon=True)
    kernel_runner.start()
    connect_future = asyncio.run_coroutine_threadsafe(
        _connected(reauth=True, request_timeout_s=1.0), kernel_loop
    )
    client, _ = connect_future.result(timeout=5.0)
    panel.auth = "silent"
    waiter: concurrent.futures.Future[dict[str, object]] = concurrent.futures.Future()
    real_prod = loop_bridge_mod.run_on_loop
    hop_timeout_s = 0.05
    fn_started = threading.Event()
    fn_release = threading.Event()
    hop_returned = threading.Event()
    held_invoke: list[Callable[[], None]] = []
    client_loop = kernel_loop
    hop_spies = _install_loop_hop_run_spies()

    def _hold_schedule(callback: Callable[[], None]) -> None:
        if held_invoke:
            return
        held_invoke.append(callback)

    def _slow_run(
        loop: asyncio.AbstractEventLoop,
        fn: Callable[[], Any],
        /,
        *,
        timeout_s: float,
        schedule: Callable[[Callable[[], None]], None] | None = None,
        new_finished: Callable[[], threading.Event] | None = None,
    ) -> Any:
        del schedule, timeout_s, new_finished

        def _blocked() -> Any:
            fn_started.set()
            fn_release.wait()
            return fn()

        try:
            return _bounded_run_on_loop(
                loop,
                _blocked,
                timeout_s=hop_timeout_s,
                real_run=real_prod,
                join_timeout_s=5.0,
                schedule=_hold_schedule,
                new_finished=hop_spies.new_finished,
            )
        finally:
            hop_returned.set()

    monkeypatch.setattr(loop_bridge_mod, "run_on_loop", _slow_run)
    monkeypatch.setattr(client_mod, "run_on_loop", _slow_run)

    def _sync_auth() -> Any:
        return client.request(
            ("control", "authenticate"),
            pin=DUMMY_PIN,
            opaque=waiter,
        )

    sync_caller = _start_bounded_sync_caller(_sync_auth)
    try:
        await _until(lambda: any(_outbound_is_authenticate(m) for m in panel.wire()), timeout_s=5.0)
        waiter.set_result({"success": True, "error_code": 0})
        await _until(lambda: bool(held_invoke), timeout_s=5.0)
        client_loop.call_soon_threadsafe(held_invoke.pop())
        assert await asyncio.to_thread(fn_started.wait, 5.0)
        await _await_timed_hop_wait_entered(hop_spies)
        await asyncio.to_thread(
            lambda: _assert_recorded_hop_wait_timeout_s(hop_spies, hop_timeout_s)
        )
        await _await_lost_cancel_before_return(hop_spies, hop_returned)
        assert not hop_returned.is_set()
        assert hop_spies.wait_timeouts[1] is None
        assert sync_caller.is_alive()
        await asyncio.to_thread(fn_release.set)
        result = await _join_bounded_sync_caller(sync_caller)
        assert hop_returned.is_set()
        assert result.ok is client.authenticated
        assert client.authenticated is True
    finally:
        fn_release.set()
        await _release_held_loop_hop_invoke(client_loop, held_invoke, sync_caller)
    disconnect_future = asyncio.run_coroutine_threadsafe(client.async_disconnect(), kernel_loop)
    disconnect_future.result(timeout=5.0)
    kernel_loop.call_soon_threadsafe(kernel_loop.stop)
    kernel_runner.join(timeout=5.0)
    with contextlib.suppress(RuntimeError):
        kernel_loop.close()


@pytest.mark.asyncio
async def test_deliberate_close_event_clears_pin_even_with_opt_in(panel: _FakePanel) -> None:
    client, _ = await _connected(reauth=True)
    assert await _authenticate(client) is True
    await client.async_disconnect()  # the kernel reports reason="closed"
    assert client.authenticated is False
    await client.async_connect(HOST, 2101, KEYS)
    await _settle()
    assert panel.auth_requests() == []
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_session_change_clears_pin_for_refresh_csm(panel: _FakePanel) -> None:
    client, _ = await _connected(request_timeout_s=0.05)
    assert await _authenticate(client) is True
    await client.async_refresh_csm()
    first = panel.session
    assert len(_pin_messages(first.sent)) == 2  # authenticate + the refresh's authenticate
    # A new session (new session_id) without a link-drop event in between.
    await client.async_connect(HOST, 2101, KEYS)
    assert panel.session is not first
    await client.async_refresh_csm()
    assert _pin_messages(panel.session.sent) == []
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_refresh_csm_returns_at_once_when_no_csm_changed(panel: _FakePanel) -> None:
    client, _ = await _connected(request_timeout_s=60.0)
    first = await asyncio.wait_for(client.async_refresh_csm(), timeout=5.0)
    second = await asyncio.wait_for(client.async_refresh_csm(), timeout=5.0)
    assert second == first
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_refresh_csm_returns_the_changed_csm(panel: _FakePanel) -> None:
    client, _ = await _connected(request_timeout_s=60.0)
    before = await asyncio.wait_for(client.async_refresh_csm(), timeout=5.0)
    panel.overrides[("area", "get_table_info")] = lambda msg: {
        "seq": msg["seq"],
        "area": {"get_table_info": {"error_code": 0, "table_csm": 7}},
    }
    after = await asyncio.wait_for(client.async_refresh_csm(), timeout=5.0)
    assert after.table_csms["area"] == 7
    assert after.version == before.version + 1
    assert client.get_csm_snapshot() == after
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_refresh_csm_still_waits_for_a_reply_that_has_not_arrived(
    panel: _FakePanel,
) -> None:
    client, _ = await _connected(request_timeout_s=0.05)
    before = await client.async_refresh_csm()
    panel.hold_routes.add(("area", "get_table_info"))
    panel.overrides[("zone", "get_table_info")] = lambda msg: {
        "seq": msg["seq"],
        "zone": {"get_table_info": {"error_code": 0, "table_csm": 9}},
    }
    after = await client.async_refresh_csm()
    assert after.table_csms["zone"] == 9
    assert after.version == before.version + 1
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_refresh_csm_waits_for_the_held_area_reply(panel: _FakePanel) -> None:
    client, _ = await _connected(request_timeout_s=60.0)
    before = await client.async_refresh_csm()
    panel.hold_routes.add(("area", "get_table_info"))
    panel.overrides[("zone", "get_table_info")] = lambda msg: {
        "seq": msg["seq"],
        "zone": {"get_table_info": {"error_code": 0, "table_csm": 9}},
    }
    refresh = asyncio.ensure_future(client.async_refresh_csm())
    await _until(lambda: bool(panel.held))
    await _settle()
    assert not refresh.done()
    panel.release_held()
    after = await asyncio.wait_for(refresh, timeout=5.0)
    assert after.table_csms["zone"] == 9
    assert after.version == before.version + 1
    await client.async_disconnect()


# ---------------------------------------------------------------- D5


def _discovery_reply(ipv4: str, *, port: object = 2101) -> bytes:
    return json.dumps(
        {
            "ELKWC2017": "dummy",
            "MAC_ADDR": "aa:bb:cc:dd:ee:ff",
            "IPV4_ADDR": ipv4,
            "LISTEN_PORT": port,
            "ENCRYPTED_LISTEN_PORT": 2601,
            "NAME": "Dummy",
        }
    ).encode()


class _FakeTransport:
    def __init__(self, protocol: Any, replies: list[tuple[bytes, tuple[str, int]]]) -> None:
        self._protocol = protocol
        self._replies = replies

    def sendto(self, data: bytes, addr: object) -> None:
        del data, addr
        loop = asyncio.get_running_loop()
        for payload, src in self._replies:
            loop.call_soon(self._protocol.datagram_received, payload, src)

    def close(self) -> None:
        pass


def _patch_endpoint(
    monkeypatch: pytest.MonkeyPatch, replies: list[tuple[bytes, tuple[str, int]]]
) -> None:
    loop = asyncio.get_running_loop()

    async def fake_endpoint(factory: Any, **_k: Any) -> tuple[Any, Any]:
        protocol = factory()
        return _FakeTransport(protocol, replies), protocol

    monkeypatch.setattr(loop, "create_datagram_endpoint", fake_endpoint)


def _no_socket() -> Any:
    return cast(Any, object())


@pytest.mark.asyncio
async def test_unicast_discovery_ignores_other_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_endpoint(monkeypatch, [(_discovery_reply("203.0.113.5"), ("198.51.100.9", 2362))])
    result = await async_discover_host(HOST, timeout=0.2, socket_factory=_no_socket)
    assert result is None


@pytest.mark.asyncio
async def test_unicast_discovery_returns_queried_address(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_endpoint(monkeypatch, [(_discovery_reply("203.0.113.5"), (HOST, 2362))])
    result = await async_discover_host(HOST, timeout=0.2, socket_factory=_no_socket)
    assert result is not None
    assert result.host == HOST


@pytest.mark.asyncio
@pytest.mark.parametrize("port", [99999999, 0, -1, 65536, "x", True])
async def test_discovery_rejects_out_of_range_port(
    port: object, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _patch_endpoint(monkeypatch, [(_discovery_reply(HOST, port=port), (HOST, 2362))])
    found = await AIOELKDiscovery().async_scan(timeout=0.2, address=HOST, sock=_no_socket())
    assert found == []
    assert "port out of range" in caplog.text
    ignored = [r for r in caplog.records if "port out of range" in r.getMessage()]
    assert all("aa:bb:cc:dd:ee:ff" not in r.getMessage() for r in ignored)


@pytest.mark.asyncio
async def test_broadcast_discovery_flags_address_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_endpoint(
        monkeypatch,
        [
            (_discovery_reply("203.0.113.5"), ("198.51.100.9", 2362)),
            (_discovery_reply("198.51.100.7"), ("198.51.100.7", 2362)),
        ],
    )
    found = await AIOELKDiscovery().async_scan(timeout=0.2, sock=_no_socket())
    by_source = {s.source_host: s for s in found}
    assert by_source["198.51.100.9"].address_mismatch is True
    assert by_source["198.51.100.7"].address_mismatch is False


@pytest.mark.asyncio
async def test_discovery_non_object_reply_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_endpoint(monkeypatch, [(b'["ELKWC2017"]', (HOST, 2362))])
    found = await AIOELKDiscovery().async_scan(timeout=0.2, address=HOST, sock=_no_socket())
    assert found == []


_DISCOVERY_SECRET_MAC = "DD:MM:YY:SE:CR:ET"
_DISCOVERY_SECRET_SERIAL = "DUMMY-SERIAL-0001"


def _discovery_reply_with_secrets(ipv4: str = HOST) -> bytes:
    return json.dumps(
        {
            "MAC_ADDR": _DISCOVERY_SECRET_MAC,
            "SERIAL": _DISCOVERY_SECRET_SERIAL,
            "IPV4_ADDR": ipv4,
            "LISTEN_PORT": 2101,
            "ENCRYPTED_LISTEN_PORT": 2601,
            "NAME": "Dummy",
            "MAGIC": "ELKWC2017",
        }
    ).encode()


@pytest.mark.asyncio
async def test_discovery_scan_debug_log_redacts_udp_reply(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    raw = _discovery_reply_with_secrets()
    _patch_endpoint(monkeypatch, [(raw, (HOST, 2362))])
    await AIOELKDiscovery().async_scan(timeout=0.2, address=HOST, sock=_no_socket())
    log_text = caplog.text
    assert _DISCOVERY_SECRET_MAC not in log_text
    assert _DISCOVERY_SECRET_SERIAL not in log_text
    assert "discover:" in log_text
    assert f"<bytes:{len(raw)}>" in log_text


# ---------------------------------------------------------------- D6


_KEY = bytes(range(16))


def _frame(envelope_seq: int) -> bytes:
    payload = json.dumps({"seq": 0, "area": {"get_status": {"area_id": 1}}}).encode()
    proto, ct = encrypt_schema0_envelope(
        payload=payload, session_key=_KEY, envelope_seq=envelope_seq
    )
    return frame_build(protocol_byte=proto, data_frame=ct)


class _FrameSocket:
    """A TCP socket that delivers the given frames, then times out."""

    def __init__(self, frames: list[bytes]) -> None:
        self.frames = frames

    def settimeout(self, _t: float | None) -> None:
        return None

    def setsockopt(self, *_a: object) -> None:
        return None

    def connect(self, _addr: object) -> None:
        return None

    def recv(self, _n: int) -> bytes:
        if self.frames:
            return self.frames.pop(0)
        raise TimeoutError

    def sendall(self, _data: bytes) -> None:
        return None

    def shutdown(self, _how: int) -> None:
        return None

    def close(self) -> None:
        return None


def _connected_session(
    monkeypatch: pytest.MonkeyPatch, frames: list[bytes], *, wire_log: bool = False
) -> Session:
    """A Session that ran connect() (HELLO faked) and will receive ``frames``."""
    sock = _FrameSocket(frames)
    monkeypatch.setattr(socket, "socket", lambda *_a, **_k: sock)
    monkeypatch.setattr(
        session_mod,
        "perform_hello",
        lambda **_k: SessionKeys(session_id=1, session_key_hex=_KEY.hex(), hmac_key_hex="00" * 32),
    )
    s = Session(
        SessionConfig(host=HOST, auto_receive=False, wire_log=wire_log),
        client_identity=linking.E27Identity("1", "2", "0", "0", "0"),
        link_key_hex="00" * 16,
    )
    s.connect()
    return s


def _seq_logs(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == level and "envelope seq did not increase" in r.getMessage()
    ]


def test_replayed_frame_warns_once_and_is_kept(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    frame = _frame(7)
    s = _connected_session(monkeypatch, [frame, frame, frame])
    first = s.recv_json(timeout_s=1)
    assert _seq_logs(caplog, logging.WARNING) == []
    second = s.recv_json(timeout_s=1)
    third = s.recv_json(timeout_s=1)
    assert first == second == third  # warn-only: never dropped
    assert _seq_logs(caplog, logging.WARNING) == [
        "Inbound envelope seq did not increase (last=7 got=7); frame kept"
    ]
    assert _seq_logs(caplog, logging.DEBUG) == [
        "Inbound envelope seq did not increase (last=7 got=7); count=2"
    ]


def test_rx_seq_tracker_resets_for_new_session(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    s = _connected_session(monkeypatch, [_frame(9)])
    s.recv_json(timeout_s=1)
    # A new HELLO session starts the tracker afresh: seq 1 after 9 is fine.
    monkeypatch.setattr(session_mod.socket, "socket", lambda *_a, **_k: _FrameSocket([_frame(1)]))
    s.connect()
    s.recv_json(timeout_s=1)
    assert _seq_logs(caplog, logging.WARNING) == []
    # Within that session, a lower seq still warns.
    monkeypatch.setattr(
        session_mod.socket, "socket", lambda *_a, **_k: _FrameSocket([_frame(5), _frame(4)])
    )
    s.connect()
    s.recv_json(timeout_s=1)
    s.recv_json(timeout_s=1)
    assert _seq_logs(caplog, logging.WARNING) == [
        "Inbound envelope seq did not increase (last=5 got=4); frame kept"
    ]


# ---------------------------------------------------------------- D7


class _ChunkSocket:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks

    def settimeout(self, _t: float | None) -> None:
        pass

    def recv(self, _n: int) -> bytes:
        if self.chunks:
            return self.chunks.pop(0)
        raise TimeoutError


def test_discovery_nonce_split_across_chunks() -> None:
    raw = b'{"ELKWC2017":"dummy","nonce":"DUMMYNONCE"}'
    sock = _ChunkSocket([raw[:15], raw[15:]])
    deadline = LinkDeadline.from_duration(1.0, monotonic=lambda: 0.0)
    assert linking.wait_for_discovery_nonce(cast(Any, sock), deadline=deadline) == "DUMMYNONCE"


def test_discovery_cap_keeps_split_hello_prefix() -> None:
    """Over the cap, the newest bytes are kept, not just the last chunk (Bugbot)."""
    raw = b'{"ELKWC2017":"dummy","nonce":"DUMMYNONCE"}'
    junk = b"x" * (linking.DISCOVERY_BUFFER_MAX - 22)
    sock = _ChunkSocket([junk, raw[:20], raw[20:]])
    assert len(junk) + len(raw) > linking.DISCOVERY_BUFFER_MAX
    deadline = LinkDeadline.from_duration(1.0, monotonic=lambda: 0.0)
    assert linking.wait_for_discovery_nonce(cast(Any, sock), deadline=deadline) == "DUMMYNONCE"


def test_discovery_invalid_json_is_an_error_not_need_more_data() -> None:
    sock = _ChunkSocket([b'{"ELKWC2017":"dummy","nonce":}'])
    with pytest.raises(E27ProtocolError):
        linking.wait_for_discovery_nonce(
            cast(Any, sock), deadline=LinkDeadline.from_duration(1.0, monotonic=lambda: 0.0)
        )


def test_discovery_buffer_capped_for_large_nonceless_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sizes: list[int] = []
    real_parse = linking.parse_discovery_hello_and_local

    def spy(data: bytes) -> tuple[str | None, str | None]:
        sizes.append(len(data))
        return real_parse(data)

    monkeypatch.setattr(linking, "parse_discovery_hello_and_local", spy)
    obj = b'{"filler":"' + b"x" * 50 + b'"}'
    stream = b'{"ELKWC2017":"dummy"}' + obj * (1_000_000 // len(obj))
    chunks = [stream[i : i + 4096] for i in range(0, len(stream), 4096)]
    from elke27_lib.errors import E27LinkTimeout

    timeout_s = 1.0
    start = time.monotonic()
    deadline = LinkDeadline.from_duration(timeout_s, monotonic=time.monotonic)
    with pytest.raises(E27LinkTimeout):
        linking.wait_for_discovery_nonce(cast(Any, _ChunkSocket(chunks)), deadline=deadline)
    assert time.monotonic() - start <= timeout_s + 2
    assert sizes
    assert max(sizes) <= linking.DISCOVERY_BUFFER_MAX


@pytest.mark.asyncio
async def test_paged_block_count_over_cap_is_protocol_error(panel: _FakePanel) -> None:
    client = Elke27Client()
    await client.async_connect(HOST, 2101, KEYS)
    await _settle()
    panel.overrides[("zone", "get_configured")] = lambda msg: {
        "seq": msg["seq"],
        "zone": {"get_configured": {"block_id": 1, "block_count": 10_000, "zones": [1]}},
    }
    before = len(panel.session.sent)
    result = await asyncio.wait_for(client.async_execute("zone_get_configured"), timeout=1.0)
    assert result.ok is False
    assert isinstance(result.error, ProtocolError)
    assert str(MAX_PAGED_BLOCK_COUNT) in str(result.error)
    requested = [m for m in panel.session.sent[before:] if "zone" in m]
    assert len(requested) == 1  # no second block requested
    await client.async_disconnect()


def _conn_event() -> ConnectionStateChanged:
    return ConnectionStateChanged(
        kind=ConnectionStateChanged.KIND,
        at=0.0,
        seq=None,
        classification="LOCAL",
        route=("__local__", ConnectionStateChanged.KIND),
        session_id=1,
        connected=True,
        reason=None,
    )


def _emit(kernel: E27Kernel, count: int) -> None:
    ctx = cast(
        Any,
        type(
            "Ctx",
            (),
            {"seq": None, "classification": "LOCAL", "route": ("a", "b"), "session_id": 1},
        )(),
    )
    for _ in range(count):
        kernel.emit(_conn_event(), ctx)


@pytest.mark.parametrize(
    ("maxlen", "kept"),
    [(None, DEFAULT_EVENT_QUEUE_MAXLEN), (0, DEFAULT_EVENT_QUEUE_MAXLEN + 2), (3, 3)],
)
def test_event_deque_bounds(maxlen: int | None, kept: int) -> None:
    assert DEFAULT_EVENT_QUEUE_MAXLEN == 4096
    kernel = E27Kernel(event_queue_maxlen=maxlen)
    _emit(kernel, DEFAULT_EVENT_QUEUE_MAXLEN + 2)
    assert len(kernel.drain_events()) == kept
    assert kernel.events_dropped == DEFAULT_EVENT_QUEUE_MAXLEN + 2 - kept


def test_event_deque_drop_logged_once_at_debug(caplog: pytest.LogCaptureFixture) -> None:
    kernel = E27Kernel(event_queue_maxlen=2)
    caplog.set_level(logging.DEBUG)
    _emit(kernel, 5)
    assert len(kernel.drain_events()) == 2
    assert kernel.events_dropped == 3
    full = [r for r in caplog.records if "Event queue full" in r.getMessage()]
    assert len(full) == 1 and full[0].levelno == logging.DEBUG
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_default_event_queue_full_with_subscriber_logs_no_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A subscriber-only client (as in Home Assistant) fills the default deque quietly."""
    kernel = E27Kernel()
    delivered: list[object] = []
    kernel.subscribe(delivered.append)
    caplog.set_level(logging.DEBUG)
    _emit(kernel, DEFAULT_EVENT_QUEUE_MAXLEN + 4)
    assert len(delivered) == DEFAULT_EVENT_QUEUE_MAXLEN + 4
    assert kernel.events_dropped == 4
    elke_warnings = [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name.startswith("elke27_lib")
    ]
    assert not elke_warnings


_HELLO_LOG = "elke27_lib.hello_thread"
_SESSION_LOG = "elke27_lib.session_thread"
_DUMMY_HELLO_TOKEN = "dummy-token-127"
_DUMMY_HELLO_PW = "dummy-pw-123"
_DUMMY_HELLO_MN = "dummy-mn-130"
_DUMMY_HELLO_SN = "dummy-sn-130"
_DUMMY_HELLO_FWVER = "dummy-fwver-130"
_DUMMY_HELLO_HWVER = "dummy-hwver-130"
_DUMMY_HELLO_OSVER = "dummy-osver-130"
_DUMMY_PREHELLO_JUNK = "dummy-prehello-junk-130"


class _HelloConnSocket:
    def __init__(self, *, predata: bytes = b"", timeout: float | None = 0.5) -> None:
        self._predata = predata
        self._timeout = timeout

    def gettimeout(self) -> float | None:
        return self._timeout

    def settimeout(self, timeout: float | None) -> None:
        self._timeout = timeout

    def connect(self, _addr: object) -> None:
        return None

    def recv(self, _n: int) -> bytes:
        if self._predata:
            data, self._predata = self._predata, b""
            return data
        return b""

    def sendall(self, _data: bytes, _flags: int = 0) -> None:
        return None

    def close(self) -> None:
        return None

    def shutdown(self, _how: int) -> None:
        return None

    def fileno(self) -> int:
        return -1


def _session_connect_cfg(*, hello_timeout_s: float = 1.0) -> SessionConfig:
    return SessionConfig(
        host=HOST,
        port=2101,
        io_timeout_s=0.5,
        hello_timeout_s=hello_timeout_s,
        keepalive_enabled=False,
    )


def _hello_identity() -> linking.E27Identity:
    return linking.E27Identity(mn="0222", sn="001122334455", fwver="1.0", hwver="1.0", osver="1.0")


def _hello_identity_diagnostics() -> linking.E27Identity:
    return linking.E27Identity(
        mn=_DUMMY_HELLO_MN,
        sn=_DUMMY_HELLO_SN,
        fwver=_DUMMY_HELLO_FWVER,
        hwver=_DUMMY_HELLO_HWVER,
        osver=_DUMMY_HELLO_OSVER,
    )


def _wire_hello_session_connect(
    monkeypatch: pytest.MonkeyPatch,
    *,
    sock: _HelloConnSocket,
    recv_batches: list[list[dict[str, Any]]] | None = None,
    pre_parse: list[dict[str, Any]] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> None:
    monkeypatch.setattr(socket, "socket", lambda *_a, **_k: sock)
    monkeypatch.setattr(hello_mod, "send_unframed_json", lambda *_a, **_k: None)
    if pre_parse is not None:
        monkeypatch.setattr(
            hello_mod, "recv_cleartext_json_objects_from_bytes", lambda _d: pre_parse
        )
    if recv_batches is not None:
        batches = list(recv_batches)

        def _recv(*_a: object, **_k: object) -> list[dict[str, Any]]:
            if batches:
                return batches.pop(0)
            return []

        monkeypatch.setattr(hello_mod, "recv_cleartext_json_objects", _recv)
    if monotonic is not None:
        monkeypatch.setattr(hello_mod.time, "monotonic", monotonic)


def _successful_hello_patches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        hello_mod,
        "decrypt_key_field_with_linkkey",
        lambda **_kwargs: b"\x00" * 16 if _kwargs["ciphertext_hex"] == "aa" else b"\x00" * 32,
    )


def test_pre_hello_debug_log_redacts_predata_bytes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pre = json.dumps({"local": {"token": _DUMMY_HELLO_TOKEN, "pw": _DUMMY_HELLO_PW}}).encode()
    sock = _HelloConnSocket(predata=pre)
    _wire_hello_session_connect(
        monkeypatch,
        sock=sock,
        pre_parse=[{"local": {"token": _DUMMY_HELLO_TOKEN}}],
        recv_batches=[
            [{"hello": {"session_id": 3, "sk": "aa", "shm": "bb", "error_code": 0}}],
        ],
    )
    _successful_hello_patches(monkeypatch)
    monkeypatch.setattr(hello_mod.time, "monotonic", lambda: 0.0)
    caplog.set_level(logging.DEBUG, logger=_HELLO_LOG)
    s = session_mod.Session(
        _session_connect_cfg(hello_timeout_s=1.0),
        client_identity=_hello_identity(),
        link_key_hex="cc" * 16,
    )
    s.connect()
    assert _DUMMY_HELLO_TOKEN not in caplog.text and _DUMMY_HELLO_PW not in caplog.text
    assert pre.hex() not in caplog.text
    assert f"<bytes:{len(pre)}>" in caplog.text
    assert "Pre-HELLO bytes received" in caplog.text


def test_pre_hello_debug_log_redaction_mutation_would_leak_hex(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pre = json.dumps({"local": {"token": _DUMMY_HELLO_TOKEN}}).encode()
    sock = _HelloConnSocket(predata=pre)
    _wire_hello_session_connect(
        monkeypatch,
        sock=sock,
        pre_parse=[{"local": {"token": _DUMMY_HELLO_TOKEN}}],
        recv_batches=[
            [{"hello": {"session_id": 3, "sk": "aa", "shm": "bb", "error_code": 0}}],
        ],
    )
    _successful_hello_patches(monkeypatch)
    monkeypatch.setattr(hello_mod.time, "monotonic", lambda: 0.0)

    def _passthrough_bytes(obj: object) -> object:
        if isinstance(obj, (bytes, bytearray)):
            return obj.hex()
        return obj

    monkeypatch.setattr(hello_mod, "redact_for_diagnostics", _passthrough_bytes)
    caplog.set_level(logging.DEBUG, logger=_HELLO_LOG)
    s = session_mod.Session(
        _session_connect_cfg(), client_identity=_hello_identity(), link_key_hex="cc" * 16
    )
    s.connect()
    assert pre.hex() in caplog.text


def _hello_timeout_monotonic() -> Callable[[], float]:
    ticks = iter((0.0, 0.0, 0.0, 2.0))

    def _monotonic() -> float:
        try:
            return next(ticks)
        except StopIteration:
            return 2.0

    return _monotonic


def test_missing_hello_debug_log_redacts_received_json(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sock = _HelloConnSocket()
    payload = dict(SYSTEM_GET_ATTRIBS_DUMMY)

    _wire_hello_session_connect(
        monkeypatch,
        sock=sock,
        recv_batches=[[{"system": {"get_attribs": payload}}]],
        monotonic=_hello_timeout_monotonic(),
    )
    caplog.set_level(logging.DEBUG, logger=_HELLO_LOG)
    s = session_mod.Session(
        _session_connect_cfg(), client_identity=_hello_identity(), link_key_hex="cc" * 16
    )
    with pytest.raises(session_mod.SessionProtocolError) as ei:
        s.connect()
    hello_err = ei.value.__cause__
    assert isinstance(hello_err, E27HelloTimeout)
    ctx = hello_err.context
    assert ctx is not None
    assert ctx.detail is not None
    for secret in (payload["pw"], payload["cloud_pw"], payload["access"], payload["pwd"]):
        assert secret not in caplog.text
        assert secret not in str(hello_err)
        assert secret not in str(ei.value)
        assert secret not in ctx.detail
    assert "HELLO response missing 'hello'" in caplog.text
    assert "***" in caplog.text
    assert "***" in ctx.detail


def test_missing_hello_debug_log_redaction_mutation_would_leak_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sock = _HelloConnSocket()
    payload = dict(SYSTEM_GET_ATTRIBS_DUMMY)

    _wire_hello_session_connect(
        monkeypatch,
        sock=sock,
        recv_batches=[[{"system": {"get_attribs": payload}}]],
        monotonic=_hello_timeout_monotonic(),
    )
    monkeypatch.setattr(hello_mod, "redact_for_diagnostics", lambda obj: obj)
    caplog.set_level(logging.DEBUG, logger=_HELLO_LOG)
    s = session_mod.Session(
        _session_connect_cfg(), client_identity=_hello_identity(), link_key_hex="cc" * 16
    )
    with pytest.raises(session_mod.SessionProtocolError) as ei:
        s.connect()
    hello_err = ei.value.__cause__
    assert isinstance(hello_err, E27HelloTimeout)
    ctx = hello_err.context
    assert ctx is not None and ctx.detail is not None
    assert payload["pw"] in caplog.text or payload["pw"] in ctx.detail


def test_hello_request_payload_debug_log_hides_identity_values(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sock = _HelloConnSocket()
    _wire_hello_session_connect(
        monkeypatch,
        sock=sock,
        recv_batches=[
            [{"hello": {"session_id": 3, "sk": "aa", "shm": "bb", "error_code": 0}}],
        ],
    )
    _successful_hello_patches(monkeypatch)
    monkeypatch.setattr(hello_mod.time, "monotonic", lambda: 0.0)
    caplog.set_level(logging.DEBUG, logger=_HELLO_LOG)
    s = session_mod.Session(
        _session_connect_cfg(),
        client_identity=_hello_identity_diagnostics(),
        link_key_hex="cc" * 16,
    )
    s.connect()
    text = caplog.text
    for secret in (
        _DUMMY_HELLO_MN,
        _DUMMY_HELLO_SN,
        _DUMMY_HELLO_FWVER,
        _DUMMY_HELLO_HWVER,
        _DUMMY_HELLO_OSVER,
    ):
        assert secret not in text
    assert "Hello request payload" in text


def test_pre_hello_json_parse_failure_log_hides_input(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pre = _DUMMY_PREHELLO_JUNK.encode()
    sock = _HelloConnSocket(predata=pre)

    def _raise_decode(_data: bytes) -> list[dict[str, Any]]:
        raise json.JSONDecodeError(_DUMMY_PREHELLO_JUNK, _DUMMY_PREHELLO_JUNK, 0)

    _wire_hello_session_connect(
        monkeypatch,
        sock=sock,
        recv_batches=[
            [{"hello": {"session_id": 3, "sk": "aa", "shm": "bb", "error_code": 0}}],
        ],
    )
    monkeypatch.setattr(hello_mod, "recv_cleartext_json_objects_from_bytes", _raise_decode)
    _successful_hello_patches(monkeypatch)
    monkeypatch.setattr(hello_mod.time, "monotonic", lambda: 0.0)
    caplog.set_level(logging.DEBUG, logger=_HELLO_LOG)
    s = session_mod.Session(
        _session_connect_cfg(),
        client_identity=_hello_identity(),
        link_key_hex="cc" * 16,
    )
    s.connect()
    assert _DUMMY_PREHELLO_JUNK not in caplog.text
    assert "Pre-HELLO JSON parse failed" in caplog.text


def test_session_wire_log_debug_hides_frame_hex(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    frame = _frame(3)
    caplog.set_level(logging.DEBUG, logger=_SESSION_LOG)
    s = _connected_session(monkeypatch, [frame], wire_log=True)
    s.recv_json(timeout_s=1)
    text = caplog.text
    assert frame.hex() not in text
    assert "RX frame_no_crc (" in text
    assert " bytes)" in text


def test_session_wire_log_debug_redaction_mutation_would_leak_hex(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    frame = _frame(4)
    original_debug = session_mod.logger.debug

    def _debug_with_hex_leak(msg: str, *args: Any, **kwargs: Any) -> None:
        if msg == "RX frame_no_crc (%d bytes)":
            original_debug("RX frame_no_crc (%d bytes): %s", args[0], frame.hex(), **kwargs)
            return
        original_debug(msg, *args, **kwargs)

    monkeypatch.setattr(session_mod.logger, "debug", _debug_with_hex_leak)
    caplog.set_level(logging.DEBUG, logger=_SESSION_LOG)
    s = _connected_session(monkeypatch, [frame], wire_log=True)
    s.recv_json(timeout_s=1)
    assert frame.hex() in caplog.text


def test_run_on_loop_forwards_fn_error() -> None:
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()

    def _boom() -> int:
        raise ValueError("boom")

    try:
        with pytest.raises(ValueError, match="boom"):
            _bounded_run_on_loop(
                loop,
                _boom,
                timeout_s=5.0,
                real_run=loop_bridge_mod.run_on_loop,
            )
    finally:
        loop.call_soon_threadsafe(loop.stop)
        runner.join(timeout=5.0)
        loop.close()


def test_run_on_loop_forwards_runtime_error_from_fn() -> None:
    loop = asyncio.new_event_loop()
    runner = threading.Thread(target=loop.run_forever, daemon=True)
    runner.start()

    def _fail() -> int:
        raise RuntimeError("kernel not linked")

    try:
        with pytest.raises(RuntimeError, match="kernel not linked"):
            _bounded_run_on_loop(
                loop,
                _fail,
                timeout_s=5.0,
                real_run=loop_bridge_mod.run_on_loop,
            )
    finally:
        loop.call_soon_threadsafe(loop.stop)
        runner.join(timeout=5.0)
        loop.close()


@pytest.mark.asyncio
async def test_sync_authenticate_loop_hop_uses_request_timeout_s(
    panel: _FakePanel, monkeypatch: pytest.MonkeyPatch
) -> None:
    hop_timeout_s = 1.75
    kernel_loop = asyncio.new_event_loop()
    kernel_runner = threading.Thread(target=kernel_loop.run_forever, daemon=True)
    kernel_runner.start()
    connect_future = asyncio.run_coroutine_threadsafe(
        _connected(reauth=True, request_timeout_s=hop_timeout_s), kernel_loop
    )
    client, _ = connect_future.result(timeout=5.0)
    panel.auth = "silent"
    waiter: concurrent.futures.Future[dict[str, object]] = concurrent.futures.Future()
    hop_timeouts: list[float] = []
    real_hop = loop_bridge_mod.run_on_loop

    def _watch_hop(
        hop_loop: asyncio.AbstractEventLoop,
        fn: Callable[[], Any],
        /,
        **kwargs: Any,
    ) -> Any:
        hop_timeouts.append(kwargs["timeout_s"])
        return real_hop(hop_loop, fn, **kwargs)

    monkeypatch.setattr(client_mod, "run_on_loop", _watch_hop)

    def _sync_auth() -> Any:
        return client.request(("control", "authenticate"), pin=DUMMY_PIN, opaque=waiter)

    sync_caller = _start_bounded_sync_caller(_sync_auth)
    try:
        await _until(lambda: any(_outbound_is_authenticate(m) for m in panel.wire()), timeout_s=5.0)
        waiter.set_result({"success": True, "error_code": 0})
        result = await _join_bounded_sync_caller(sync_caller)
        assert result.ok
        assert hop_timeouts == [hop_timeout_s]
    finally:
        disconnect_future = asyncio.run_coroutine_threadsafe(client.async_disconnect(), kernel_loop)
        disconnect_future.result(timeout=5.0)
        kernel_loop.call_soon_threadsafe(kernel_loop.stop)
        kernel_runner.join(timeout=5.0)
        kernel_loop.close()
