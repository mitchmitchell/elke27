from __future__ import annotations

import asyncio
import concurrent.futures
import errno
import inspect
import math
import socket
import threading
import warnings
from dataclasses import dataclass, field
from typing import Any

import pytest

from elke27_lib import (
    Elke27AuthError,
    Elke27Client,
    Elke27ConnectionError,
    Elke27InvalidArgument,
    Elke27LinkTimeoutError,
    Elke27TimeoutError,
    LinkKeys,
    link_deadline,
)
from elke27_lib import linking_thread as linking
from elke27_lib.errors import (
    E27AuthFailed,
    E27LinkTimeout,
    E27ProvisioningTimeout,
    E27TransportError,
    InvalidCredentials,
    link_timeout_message,
)
from elke27_lib.kernel_loop import E27Kernel, KernelError
from elke27_lib.link_deadline import DEFAULT_LINK_TOTAL_TIMEOUT_S, LinkDeadline
from elke27_lib.linking_thread import E27Identity, E27LinkKeys
from test.helpers.gates import wait_thread_event
from test.helpers.panel_simulator import (
    IDENTITY as SIM_IDENTITY,
)
from test.helpers.panel_simulator import (
    LINK_API_ACCESS_CODE,
    LINK_API_PASSPHRASE,
    LINK_KEYS,
    PanelSimulator,
)

HELLO = b'{"ELKWC2017":"x","nonce":"n"}'
G8_HELLO = b'{"ELKWC2017":"Hello","nonce":"n"}'
IDENTITY_MAP = {"mn": "222", "sn": "00000001"}


@dataclass
class VirtualClock:
    now: float = 0.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


@dataclass
class ScriptedLinkSocket:
    clock: VirtualClock
    recv_steps: list[object] = field(default_factory=list)
    connect_delay: float = 0.0
    send_delay: float = 0.0
    connect_errno: int | None = None
    connect_so_error: int = 0
    sent: list[bytes] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)
    worker_wait: threading.Event | None = None
    stall_after_worker_wait: threading.Event | None = None
    closed_event: threading.Event | None = None
    recv_calls: int = 0
    closed: bool = False
    _timeout: float | None = None
    _blocking: bool = True

    def gettimeout(self) -> float | None:
        return self._timeout

    def settimeout(self, value: float | None) -> None:
        if value is not None:
            self.timeouts.append(float(value))
        self._timeout = value

    def getblocking(self) -> bool:
        return self._blocking

    def setblocking(self, value: bool) -> None:
        self._blocking = value

    def connect_ex(self, _address: object) -> int:
        self.clock.advance(self.connect_delay)
        if self.connect_errno is not None:
            return int(self.connect_errno)
        return 0

    def getsockopt(self, _level: int, optname: int) -> int:
        if optname == socket.SO_ERROR:
            return self.connect_so_error
        raise OSError("unexpected getsockopt")

    def recv(self, _n: int) -> bytes:
        self.recv_calls += 1
        if self.recv_calls == 1:
            if self.worker_wait is not None:
                self.worker_wait.set()
            if self.stall_after_worker_wait is not None:
                self.stall_after_worker_wait.wait(5.0)
        wait_s = float(self._timeout if self._timeout is not None else 1.0)
        if not self.recv_steps:
            self.clock.advance(wait_s)
            raise TimeoutError
        step = self.recv_steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, (int, float)):
            self.clock.advance(float(step))
            raise TimeoutError
        if isinstance(step, bytes):
            return step
        raise AssertionError(f"unexpected recv step: {step!r}")

    def sendall(self, data: bytes) -> None:
        del data
        self.clock.advance(self.send_delay)

    def close(self) -> None:
        self.closed = True
        if self.closed_event is not None:
            self.closed_event.set()


def _identity() -> E27Identity:
    return E27Identity(mn="m", sn="s", fwver="1", hwver="1", osver="1")


@dataclass
class G8Clock:
    now: float = 0.0

    def monotonic(self) -> float:
        return self.now


@dataclass
class G8Socket:
    clock: G8Clock
    deadline_expiry: float
    recv_script: list[tuple[object, ...]] = field(default_factory=list)
    connect_errno: int = 0
    connect_raises: BaseException | None = None
    send_raises: BaseException | None = None
    on_first_recv: threading.Event | None = None
    timeouts: list[tuple[float, float]] = field(default_factory=list)
    sends: list[tuple[float | None, float]] = field(default_factory=list)
    recv_calls: int = 0
    closed: bool = False
    _timeout: float | None = None
    _blocking: bool = True

    def _remaining(self) -> float:
        return max(0.0, self.deadline_expiry - self.clock.now)

    def settimeout(self, value: float | None) -> None:
        if value is not None:
            self.timeouts.append((float(value), self._remaining()))
        self._timeout = value

    def gettimeout(self) -> float | None:
        return self._timeout

    def getblocking(self) -> bool:
        return self._blocking

    def setblocking(self, value: bool) -> None:
        self._blocking = value

    def connect_ex(self, _address: object) -> int:
        if self.connect_raises is not None:
            raise self.connect_raises
        return self.connect_errno

    def getsockopt(self, _level: int, _optname: int) -> int:
        return 0

    def recv(self, _n: int) -> bytes:
        self.recv_calls += 1
        if self.on_first_recv is not None and self.recv_calls == 1:
            self.on_first_recv.set()
        handed = 1.0 if self._timeout is None else float(self._timeout)
        if self.recv_script:
            step = self.recv_script.pop(0)
            if step and step[0] == "data" and len(step) >= 3:
                wait_raw = step[1]
                payload = step[2]
                assert isinstance(wait_raw, (int, float))
                assert isinstance(payload, bytes)
                wait_s = float(wait_raw)
                if wait_s <= handed:
                    self.clock.now += wait_s
                    return payload
                self.recv_script.insert(0, ("data", wait_s - handed, payload))
        self.clock.now += handed
        raise TimeoutError

    def sendall(self, data: bytes) -> None:
        del data
        self.sends.append((self._timeout, self._remaining()))
        if self.send_raises is not None:
            raise self.send_raises

    def close(self) -> None:
        self.closed = True


def _assert_g8_socket(sock: G8Socket) -> None:
    for handed, remaining in sock.timeouts:
        assert 0.0 < handed <= min(1.0, remaining), (handed, remaining)
    for in_force, remaining in sock.sends:
        assert in_force is not None
        assert 0.0 < in_force <= min(1.0, remaining), (in_force, remaining)


def _g8_link(
    sock: G8Socket,
    clock: G8Clock,
    total: float,
    monkeypatch: pytest.MonkeyPatch,
    cancel_event: threading.Event | None = None,
) -> None:
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    linking.do_tcp_api_link(
        "127.0.0.1",
        1,
        client_identity=_identity(),
        access_code="a",
        passphrase="b",
        deadline=LinkDeadline.from_duration(total, monotonic=clock.monotonic),
        cancel_event=cancel_event,
    )


async def _await_link(client: Elke27Client, **kwargs: Any) -> LinkKeys:
    return await client.async_link(
        "127.0.0.1",
        9,
        access_code="1",
        passphrase="2",
        client_identity=IDENTITY_MAP,
        **kwargs,
    )


def _spy_link_kernel(monkeypatch: pytest.MonkeyPatch, seen: list[float]) -> None:
    async def _fake(
        _self: E27Kernel, _p: object, _i: object, _c: object, **kwargs: object
    ) -> E27LinkKeys:
        deadline = kwargs["deadline"]
        assert isinstance(deadline, LinkDeadline)
        seen.append(deadline.total_timeout_s)
        return E27LinkKeys("t", "k", "h")

    monkeypatch.setattr(E27Kernel, "link", _fake)


@dataclass
class _LinkCreds:
    access_code: str = "1"
    passphrase: str = "2"


def test_total_elapsed_never_exceeds_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(3.0, monotonic=clock.monotonic)
    sock = ScriptedLinkSocket(clock=clock, connect_errno=errno.EINPROGRESS)

    def _select(
        _r: list[object], _w: list[object], _x: list[object], timeout: float
    ) -> tuple[list[object], list[object], list[object]]:
        clock.advance(timeout)
        return [], [], []

    monkeypatch.setattr(linking.select, "select", _select)
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)

    def _never_nonce(*_a: object, **_k: object) -> str:
        raise AssertionError("should not reach discovery")

    monkeypatch.setattr(linking, "wait_for_discovery_nonce", _never_nonce)
    with pytest.raises(E27LinkTimeout) as exc_info:
        linking.do_tcp_api_link(
            "127.0.0.1",
            1,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            deadline=deadline,
            cancel_event=threading.Event(),
        )
    assert exc_info.value.phase == "connect"
    assert clock.now == 3.0
    assert all(t > 0 for t in sock.timeouts)


def test_phases_use_remaining_budget_not_original_total() -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(5.0, monotonic=clock.monotonic)
    sock = ScriptedLinkSocket(
        clock=clock,
        recv_steps=[1.0, 1.0, 1.0, 1.0, 1.0, 1.0],
    )
    with pytest.raises(E27LinkTimeout):
        linking.perform_api_link(
            sock=sock,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            mn_for_hash="m",
            discovery_nonce=b"n",
            deadline=deadline,
        )
    assert max(sock.timeouts) <= 5.0


def test_phase_on_error_for_each_phase() -> None:
    clock = VirtualClock()
    deadline = LinkDeadline(expiry=0.0, total_timeout_s=2.0, _monotonic=clock.monotonic)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        linking.socket,
        "socket",
        lambda *_a, **_k: ScriptedLinkSocket(clock=clock, connect_errno=errno.EINPROGRESS),
    )

    def _select(
        _r: list[object], _w: list[object], _x: list[object], timeout: float
    ) -> tuple[list[object], list[object], list[object]]:
        clock.advance(timeout)
        return [], [], []

    monkeypatch.setattr(linking.select, "select", _select)
    try:
        with pytest.raises(E27LinkTimeout) as exc:
            linking.do_tcp_api_link(
                "h",
                1,
                client_identity=_identity(),
                access_code="a",
                passphrase="b",
                deadline=deadline,
            )
        assert exc.value.phase == "connect"
    finally:
        monkeypatch.undo()

    clock2 = VirtualClock()
    deadline2 = LinkDeadline(expiry=0.0, total_timeout_s=2.0, _monotonic=clock2.monotonic)
    with pytest.raises(E27LinkTimeout) as exc2:
        linking.wait_for_discovery_nonce(ScriptedLinkSocket(clock=clock2), deadline=deadline2)
    assert exc2.value.phase == "discovery"

    clock3 = VirtualClock()
    deadline3 = LinkDeadline(expiry=0.0, total_timeout_s=2.0, _monotonic=clock3.monotonic)
    with pytest.raises(E27LinkTimeout) as exc3:
        linking.perform_api_link(
            sock=ScriptedLinkSocket(clock=clock3),
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            mn_for_hash="m",
            discovery_nonce=b"n",
            deadline=deadline3,
        )
    assert exc3.value.phase == "api_link"


def test_expiry_between_phases_names_next_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(1.0, monotonic=clock.monotonic)

    class _BoundarySocket(ScriptedLinkSocket):
        def recv(self, n: int) -> bytes:
            chunk = super().recv(n)
            if b"nonce" in chunk:
                self.clock.advance(1.0)
            return chunk

    inner = _BoundarySocket(
        clock=clock,
        recv_steps=[b'{"ELKWC2017":"x","nonce":"n"}'],
    )
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: inner)
    with pytest.raises(E27LinkTimeout) as exc:
        linking.do_tcp_api_link(
            "h",
            1,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            deadline=deadline,
        )
    assert exc.value.phase == "api_link"


def test_stalled_send_exhausts_same_budget() -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(2.0, monotonic=clock.monotonic)
    sock = ScriptedLinkSocket(clock=clock, send_delay=3.0)
    with pytest.raises(E27LinkTimeout) as exc:
        linking.perform_api_link(
            sock=sock,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            mn_for_hash="m",
            discovery_nonce=b"n",
            deadline=deadline,
        )
    assert exc.value.phase == "api_link"


def test_slow_valid_link_still_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(5.0, monotonic=clock.monotonic)

    class _LateFrameSocket(ScriptedLinkSocket):
        def recv(self, n: int) -> bytes:
            del n
            self.clock.advance(1.5)
            return b"\x00"

    sock = _LateFrameSocket(clock=clock, recv_steps=[])
    monkeypatch.setattr(
        linking,
        "deframe_feed",
        lambda _s, _c: [type("R", (), {"ok": True, "frame_no_crc": b"\x80\x00\x00xx"})()],
    )
    monkeypatch.setattr(
        linking,
        "decrypt_api_link_response",
        lambda **_k: (0, b'{"api_link":{"enc":"aa","hmac":"bb","error_code":0}}'),
    )
    keys = linking.perform_api_link(
        sock=sock,
        client_identity=_identity(),
        access_code="a",
        passphrase="b",
        mn_for_hash="m",
        discovery_nonce=b"n",
        deadline=deadline,
    )
    assert keys.linkkey_hex == "aa"


@pytest.mark.asyncio
async def test_refused_non_blocking_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()
    sock = ScriptedLinkSocket(
        clock=clock,
        connect_errno=errno.EINPROGRESS,
        connect_so_error=errno.ECONNREFUSED,
    )

    def _select(
        _r: list[object], _w: list[object], _x: list[object], timeout: float
    ) -> tuple[list[object], list[object], list[object]]:
        clock.advance(timeout)
        return [], [sock], []

    monkeypatch.setattr(linking.select, "select", _select)
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    client = Elke27Client()
    with pytest.raises(Elke27ConnectionError):
        await client.async_link(
            "127.0.0.1",
            9,
            access_code="a",
            passphrase="b",
            client_identity={"mn": "m", "sn": "s", "fwver": "1", "hwver": "1", "osver": "1"},
            total_timeout_s=3.0,
        )
    assert sock.recv_calls == 0


@pytest.mark.asyncio
async def test_async_link_maps_link_timeout_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Elke27Client()

    async def _fail(
        _self: E27Kernel, _panel: object, _identity: object, _creds: object, **_kw: object
    ) -> E27LinkKeys:
        raise KernelError("wrap") from E27LinkTimeout(phase="discovery", total_timeout_s=9.0)

    monkeypatch.setattr(E27Kernel, "link", _fail)
    with pytest.raises(Elke27LinkTimeoutError) as exc:
        await client.async_link(
            "1.2.3.4",
            2101,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
        )
    assert exc.value.phase == "discovery"
    assert exc.value.total_timeout_s == 9.0


@pytest.mark.asyncio
async def test_async_link_maps_provisioning_timeout_to_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()

    async def _silent(
        _self: E27Kernel, _panel: object, _identity: object, _creds: object, **_kw: object
    ) -> E27LinkKeys:
        raise KernelError("wrap") from E27ProvisioningTimeout("silent")

    monkeypatch.setattr(E27Kernel, "link", _silent)
    with pytest.raises(Elke27AuthError):
        await client.async_link(
            "1.2.3.4",
            2101,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
        )


@pytest.mark.asyncio
async def test_async_link_maps_credential_errors_to_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Elke27Client()

    async def _bad_creds(
        _self: E27Kernel, _panel: object, _identity: object, _creds: object, **_kw: object
    ) -> E27LinkKeys:
        raise KernelError("wrap") from InvalidCredentials("bad")

    monkeypatch.setattr(E27Kernel, "link", _bad_creds)
    with pytest.raises(Elke27AuthError):
        await client.async_link(
            "1.2.3.4",
            2101,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
        )

    async def _auth_failed(
        _self: E27Kernel, _panel: object, _identity: object, _creds: object, **_kw: object
    ) -> E27LinkKeys:
        raise KernelError("wrap") from E27AuthFailed("bad")

    monkeypatch.setattr(E27Kernel, "link", _auth_failed)
    with pytest.raises(Elke27AuthError):
        await client.async_link(
            "1.2.3.4",
            2101,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
        )


@pytest.mark.asyncio
async def test_async_link_default_total_timeout_is_15(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Elke27Client()
    seen: list[float] = []

    async def _fake(
        _self: E27Kernel, _panel: object, _identity: object, _creds: object, **kwargs: object
    ) -> E27LinkKeys:
        deadline = kwargs.get("deadline")
        assert isinstance(deadline, LinkDeadline)
        seen.append(deadline.total_timeout_s)
        return E27LinkKeys("t", "k", "h")

    monkeypatch.setattr(E27Kernel, "link", _fake)
    await client.async_link(
        "1.2.3.4",
        2101,
        access_code="1",
        passphrase="2",
        client_identity={"mn": "222", "sn": "00000001"},
    )
    assert seen == [DEFAULT_LINK_TOTAL_TIMEOUT_S]


@pytest.mark.asyncio
async def test_async_link_invalid_total_rejected_before_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    opened: list[bool] = []

    def _fail_open(*_a: object, **_k: object) -> E27LinkKeys:
        opened.append(True)
        return E27LinkKeys("t", "k", "h")

    monkeypatch.setattr(linking, "do_tcp_api_link", _fail_open)
    with pytest.raises(Elke27InvalidArgument):
        await client.async_link(
            "1.2.3.4",
            2101,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
            total_timeout_s=0.0,
        )
    assert opened == []


@pytest.mark.asyncio
async def test_async_link_deprecation_shim_warns_once_per_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()

    async def _fake(
        _self: E27Kernel, _panel: object, _identity: object, _creds: object, **kwargs: object
    ) -> E27LinkKeys:
        deadline = kwargs["deadline"]
        assert isinstance(deadline, LinkDeadline)
        assert deadline.total_timeout_s == 7.0
        return E27LinkKeys("t", "k", "h")

    monkeypatch.setattr(E27Kernel, "link", _fake)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await client.async_link(
            "1.2.3.4",
            2101,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
            timeout_s=7.0,
        )
        await client.async_link(
            "1.2.3.4",
            2101,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
            timeout_s=7.0,
        )
    dep = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(dep) == 2


@pytest.mark.asyncio
async def test_async_link_deprecation_conflict() -> None:
    client = Elke27Client()
    with pytest.raises(Elke27InvalidArgument):
        await client.async_link(
            "1.2.3.4",
            2101,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
            timeout_s=5.0,
            total_timeout_s=5.0,
        )


@pytest.mark.asyncio
async def test_async_link_cancelled_error_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = VirtualClock()
    worker_wait = threading.Event()
    stall = threading.Event()
    closed_event = threading.Event()
    sock = ScriptedLinkSocket(
        clock=clock,
        worker_wait=worker_wait,
        stall_after_worker_wait=stall,
        closed_event=closed_event,
        recv_steps=[1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0],
    )
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    captured: dict[str, threading.Event] = {}
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        cancel = kwargs.get("cancel_event")
        if isinstance(cancel, threading.Event):
            captured["cancel_event"] = cancel
        return await real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _spy_to_thread)
    client = Elke27Client()
    task = asyncio.create_task(
        client.async_link(
            "127.0.0.1",
            9,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
            total_timeout_s=30.0,
        )
    )
    await asyncio.to_thread(wait_thread_event, worker_wait, "worker first recv wait", 2.0)
    task.cancel()
    stall.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert captured["cancel_event"].is_set()
    await asyncio.to_thread(wait_thread_event, closed_event, "socket closed", 2.0)
    assert sock.closed is True


def test_connect_poll_aborts_when_cancelled_between_selects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(5.0, monotonic=clock.monotonic)
    cancel = threading.Event()
    sock = ScriptedLinkSocket(clock=clock, connect_errno=errno.EINPROGRESS)

    def _select(
        _r: list[object], _w: list[object], _x: list[object], timeout: float
    ) -> tuple[list[object], list[object], list[object]]:
        clock.advance(timeout)
        cancel.set()
        return [], [], []

    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    monkeypatch.setattr(linking.select, "select", _select)
    with pytest.raises(E27TransportError, match="cancelled"):
        linking.do_tcp_api_link(
            "127.0.0.1",
            1,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            deadline=deadline,
            cancel_event=cancel,
        )
    assert sock.closed is True


@pytest.mark.asyncio
async def test_async_link_cancel_during_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()
    worker_wait = threading.Event()
    stall = threading.Event()
    sock = ScriptedLinkSocket(
        clock=clock,
        connect_errno=errno.EINPROGRESS,
        worker_wait=worker_wait,
        stall_after_worker_wait=stall,
    )

    select_calls = 0

    def _select(
        _r: list[object], _w: list[object], _x: list[object], timeout: float
    ) -> tuple[list[object], list[object], list[object]]:
        nonlocal select_calls
        select_calls += 1
        if not worker_wait.is_set():
            worker_wait.set()
            stall.wait(5.0)
        clock.advance(timeout)
        if select_calls > 1:
            return [], [], []
        return [], [sock], []

    monkeypatch.setattr(linking.select, "select", _select)
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    client = Elke27Client()
    task = asyncio.create_task(
        client.async_link(
            "127.0.0.1",
            9,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
            total_timeout_s=30.0,
        )
    )
    await asyncio.to_thread(wait_thread_event, worker_wait, "connect poll wait", 2.0)
    task.cancel()
    stall.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert select_calls <= 2


@pytest.mark.asyncio
async def test_async_link_wait_for_builtin_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_wait = threading.Event()
    sock = ScriptedLinkSocket(
        clock=VirtualClock(),
        worker_wait=worker_wait,
        recv_steps=[1.0] * 30,
    )
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    client = Elke27Client()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            client.async_link(
                "127.0.0.1",
                9,
                access_code="1",
                passphrase="2",
                client_identity={"mn": "222", "sn": "00000001"},
                total_timeout_s=30.0,
            ),
            timeout=0.2,
        )


@pytest.mark.asyncio
async def test_async_link_keyboard_interrupt_passes_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _interrupt(**_kwargs: object) -> E27LinkKeys:
        raise KeyboardInterrupt()

    monkeypatch.setattr(linking, "do_tcp_api_link", lambda *_a, **kw: _interrupt(**kw))
    client = Elke27Client()
    with pytest.raises(KeyboardInterrupt):
        await client.async_link(
            "127.0.0.1",
            9,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
        )


@pytest.mark.asyncio
async def test_result_link_passes_total_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Elke27Client()
    seen: list[float] = []

    async def _fake_link(
        _self: E27Kernel, _panel: object, _identity: object, _creds: object, **kwargs: object
    ) -> E27LinkKeys:
        deadline = kwargs.get("deadline")
        assert isinstance(deadline, LinkDeadline)
        seen.append(deadline.total_timeout_s)
        return E27LinkKeys("t", "k", "h")

    monkeypatch.setattr(E27Kernel, "link", _fake_link)
    await client.link({}, _identity(), object(), total_timeout_s=12.5)
    assert seen == [12.5]


@pytest.mark.asyncio
async def test_result_link_default_total_is_15(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Elke27Client()
    seen: list[float] = []

    async def _fake_link(
        _self: E27Kernel, _panel: object, _identity: object, _creds: object, **kwargs: object
    ) -> E27LinkKeys:
        deadline = kwargs["deadline"]
        assert isinstance(deadline, LinkDeadline)
        seen.append(deadline.total_timeout_s)
        raise KernelError("wrap") from E27LinkTimeout(
            phase="api_link",
            total_timeout_s=deadline.total_timeout_s,
            api_link_sent=True,
        )

    monkeypatch.setattr(E27Kernel, "link", _fake_link)
    result = await client.link({}, _identity(), object())
    assert seen == [DEFAULT_LINK_TOTAL_TIMEOUT_S]
    assert result.ok is False
    assert isinstance(result.error, E27LinkTimeout)


@pytest.mark.asyncio
async def test_result_link_shim_warns_conflict_and_validates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    called: list[bool] = []

    async def _noop(
        _self: E27Kernel, _panel: object, _identity: object, _creds: object, **_kwargs: object
    ) -> E27LinkKeys:
        called.append(True)
        return E27LinkKeys("t", "k", "h")

    monkeypatch.setattr(E27Kernel, "link", _noop)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await client.link({}, _identity(), object(), timeout_s=7.0)
        await client.link({}, _identity(), object(), timeout_s=7.0)
    dep = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(dep) == 2

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        conflict = await client.link(
            {},
            _identity(),
            object(),
            timeout_s=5.0,
            total_timeout_s=5.0,
        )
    assert not conflict.ok
    assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]

    called.clear()
    invalid = await client.link({}, _identity(), object(), total_timeout_s=0.0)
    assert not invalid.ok
    assert called == []


@pytest.mark.asyncio
async def test_async_link_deprecation_stacklevel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        linking,
        "do_tcp_api_link",
        lambda *_a, **_k: E27LinkKeys("a", "b", "c"),
    )
    client = Elke27Client()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await client.async_link(
            "1.2.3.4",
            2101,
            access_code="1",
            passphrase="2",
            client_identity={"mn": "222", "sn": "00000001"},
            timeout_s=9.0,
        )
    dep = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(dep) == 1
    assert dep[0].filename.endswith("test_async_link_deadline.py")
    lines, start = inspect.getsourcelines(test_async_link_deprecation_stacklevel)
    await_line = start + next(
        i for i, line in enumerate(lines) if "await client.async_link" in line
    )
    timeout_line = start + next(i for i, line in enumerate(lines) if "timeout_s=9.0" in line)
    assert await_line <= dep[0].lineno <= timeout_line


@pytest.mark.asyncio
async def test_deprecation_warns_before_invalid_total() -> None:
    client = Elke27Client()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(Elke27InvalidArgument):
            await client.async_link(
                "1.2.3.4",
                2101,
                access_code="1",
                passphrase="2",
                client_identity={"mn": "222", "sn": "00000001"},
                timeout_s=0.0,
            )
    dep = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(dep) == 1


def test_link_timeout_message_generic_phase() -> None:
    assert link_timeout_message("other", 4.0) == "Link did not complete within 4 s."


def test_raise_if_expired_noop_when_time_remains() -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(3.0, monotonic=clock.monotonic)
    deadline.raise_if_expired("connect")


def test_do_tcp_api_link_expired_skips_connect_ex(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(1.0, monotonic=clock.monotonic)
    clock.advance(5.0)
    sock = ScriptedLinkSocket(clock=clock, connect_errno=errno.EINPROGRESS)
    connect_calls = 0

    def _connect_ex(self: ScriptedLinkSocket, address: object) -> int:
        nonlocal connect_calls
        connect_calls += 1
        return ScriptedLinkSocket.connect_ex(self, address)

    monkeypatch.setattr(ScriptedLinkSocket, "connect_ex", _connect_ex)
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    with pytest.raises(E27LinkTimeout):
        linking.do_tcp_api_link(
            "127.0.0.1",
            1,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            deadline=deadline,
        )
    assert connect_calls == 0


def test_do_tcp_immediate_connect_errno_raises_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = ScriptedLinkSocket(clock=VirtualClock(), connect_errno=errno.ECONNREFUSED)
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    with pytest.raises(linking.E27TransportError):
        linking.do_tcp_api_link(
            "127.0.0.1",
            1,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            deadline=LinkDeadline.from_duration(3.0),
        )


def test_send_transport_error_re_raised_before_expiry() -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(5.0, monotonic=clock.monotonic)

    class _SendFail(ScriptedLinkSocket):
        def sendall(self, data: bytes) -> None:
            del data
            raise OSError("send refused")

    sock = _SendFail(clock=clock)
    with pytest.raises(linking.E27TransportError):
        linking.perform_api_link(
            sock=sock,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            mn_for_hash="m",
            discovery_nonce=b"n",
            deadline=deadline,
        )


def test_send_timeout_with_budget_left_stays_transport_error() -> None:
    clock = G8Clock()
    sock = G8Socket(clock=clock, deadline_expiry=5.0, send_raises=TimeoutError("send"))
    with pytest.raises(E27TransportError) as exc:
        linking.perform_api_link(
            sock=sock,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            mn_for_hash="m",
            discovery_nonce=b"n",
            deadline=LinkDeadline.from_duration(5.0, monotonic=clock.monotonic),
        )
    assert not isinstance(exc.value, E27LinkTimeout)


def test_send_timeout_reflects_partial_nonce_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()

    class _Sock(ScriptedLinkSocket):
        timeout_at_send: float | None = None

        def recv(self, n: int) -> bytes:
            chunk = super().recv(n)
            if chunk == HELLO:
                self.clock.advance(0.5)
            return chunk

        def sendall(self, data: bytes) -> None:
            self.timeout_at_send = self._timeout
            super().sendall(data)

    sock = _Sock(clock=clock, recv_steps=[HELLO])
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    with pytest.raises(E27LinkTimeout) as exc:
        linking.do_tcp_api_link(
            "127.0.0.1",
            1,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            deadline=LinkDeadline.from_duration(0.75, monotonic=clock.monotonic),
        )
    assert exc.value.phase == "api_link"
    assert sock.timeout_at_send == pytest.approx(0.25)


def test_api_link_timeout_messages_differ() -> None:
    sent = link_timeout_message("api_link", 2.0, api_link_sent=True)
    not_sent = link_timeout_message("api_link", 2.0, api_link_sent=False)
    assert "no API_LINK reply" in sent
    assert "before sending API_LINK" in not_sent
    assert sent != not_sent
    for msg in (sent, not_sent):
        assert "credential" not in msg.lower()
        assert "passphrase" not in msg.lower()


def test_exact_connect_boundary_skips_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(2.0, monotonic=clock.monotonic)
    sock = ScriptedLinkSocket(clock=clock, connect_delay=2.0)
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    with pytest.raises(E27LinkTimeout) as exc:
        linking.do_tcp_api_link(
            "127.0.0.1",
            1,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            deadline=deadline,
        )
    assert exc.value.phase == "discovery"
    assert sock.recv_calls == 0


def test_nonce_after_partial_waits() -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(5.0, monotonic=clock.monotonic)
    hello = b'{"ELKWC2017":"x","nonce":"late-nonce"}'
    sock = ScriptedLinkSocket(clock=clock, recv_steps=[1.0, 1.0, hello])
    nonce = linking.wait_for_discovery_nonce(sock, deadline=deadline)
    assert nonce == "late-nonce"
    assert clock.now == 2.0


@dataclass
class _ClientSocketTracker:
    sockets: list[socket.socket] = field(default_factory=list)
    closed: list[bool] = field(default_factory=list)


def _track_client_sockets(monkeypatch: pytest.MonkeyPatch) -> _ClientSocketTracker:
    tracker = _ClientSocketTracker()
    base = socket.socket

    class TrackedSocket(base):
        def __init__(
            self,
            family: int = -1,
            type: int = -1,
            proto: int = 0,
            fileno: int | None = None,
        ) -> None:
            super().__init__(family, type, proto, fileno)
            tracker.sockets.append(self)
            tracker.closed.append(False)
            self._track_index = len(tracker.sockets) - 1

        def close(self) -> None:
            tracker.closed[self._track_index] = True
            super().close()

    monkeypatch.setattr(linking.socket, "socket", TrackedSocket)
    return tracker


def test_panel_simulator_silent_api_link_respects_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker = _track_client_sockets(monkeypatch)
    total = 1.5
    with PanelSimulator(link_api_mode="silent") as sim:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                linking.do_tcp_api_link,
                sim.host,
                sim.port,
                client_identity=SIM_IDENTITY,
                access_code=LINK_API_ACCESS_CODE,
                passphrase=LINK_API_PASSPHRASE,
                deadline=LinkDeadline.from_duration(total),
            )
            with pytest.raises(E27LinkTimeout) as exc:
                future.result(timeout=total + 2.0)
    assert exc.value.phase == "api_link"
    assert tracker.closed[0] is True


def test_panel_simulator_valid_api_link_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    tracker = _track_client_sockets(monkeypatch)
    with PanelSimulator(link_api_mode="valid") as sim:
        keys = linking.do_tcp_api_link(
            sim.host,
            sim.port,
            client_identity=SIM_IDENTITY,
            access_code=LINK_API_ACCESS_CODE,
            passphrase=LINK_API_PASSPHRASE,
            deadline=LinkDeadline.from_duration(5.0),
        )
    assert keys.linkkey_hex == LINK_KEYS.linkkey_hex
    assert tracker.closed[0] is True


def test_default_total_15_elapsed_on_silent_api_link(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()
    hello = b'{"ELKWC2017":"Hello","nonce":"n"}'
    sock = ScriptedLinkSocket(
        clock=clock,
        recv_steps=[
            hello,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
            1.0,
        ],
    )
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    with pytest.raises(E27LinkTimeout) as exc:
        linking.do_tcp_api_link(
            "127.0.0.1",
            1,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            deadline=LinkDeadline.from_duration(
                DEFAULT_LINK_TOTAL_TIMEOUT_S, monotonic=clock.monotonic
            ),
        )
    assert exc.value.total_timeout_s == DEFAULT_LINK_TOTAL_TIMEOUT_S
    assert exc.value.phase == "api_link"
    assert clock.now == DEFAULT_LINK_TOTAL_TIMEOUT_S


def test_perform_api_link_expired_before_send() -> None:
    clock = VirtualClock(now=5.0)
    deadline = LinkDeadline(expiry=5.0, total_timeout_s=5.0, _monotonic=clock.monotonic)
    sock = ScriptedLinkSocket(clock=clock)
    with pytest.raises(E27LinkTimeout) as exc:
        linking.perform_api_link(
            sock=sock,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            mn_for_hash="m",
            discovery_nonce=b"n",
            deadline=deadline,
        )
    assert exc.value.api_link_sent is False
    assert sock.sent == []
    assert "before sending API_LINK" in str(exc.value)


def test_send_error_after_expiry_that_is_not_a_timeout_stays_transport_error() -> None:
    clock = VirtualClock()

    class _ResetSock(ScriptedLinkSocket):
        def sendall(self, data: bytes) -> None:
            del data
            self.clock.advance(5.0)
            raise ConnectionResetError("reset by peer")

    with pytest.raises(E27TransportError) as exc:
        linking.perform_api_link(
            sock=_ResetSock(clock=clock),
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            mn_for_hash="m",
            discovery_nonce=b"n",
            deadline=LinkDeadline.from_duration(1.0, monotonic=clock.monotonic),
        )
    assert not isinstance(exc.value, E27LinkTimeout)


def test_send_timeout_after_expiry_maps_link_timeout() -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(1.0, monotonic=clock.monotonic)

    class _StallSend(ScriptedLinkSocket):
        def sendall(self, data: bytes) -> None:
            del data
            self.clock.advance(2.0)
            raise TimeoutError("send timed out")

    sock = _StallSend(clock=clock)
    with pytest.raises(E27LinkTimeout) as exc:
        linking.perform_api_link(
            sock=sock,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            mn_for_hash="m",
            discovery_nonce=b"n",
            deadline=deadline,
        )
    assert exc.value.phase == "api_link"
    assert exc.value.api_link_sent is False
    assert "before sending API_LINK" in str(exc.value)
    assert all(0 < t <= 1.0 for t in sock.timeouts)


@pytest.mark.asyncio
async def test_async_link_silent_api_link_reports_api_link_phase() -> None:
    with PanelSimulator(link_api_mode="silent") as sim:
        with pytest.raises(Elke27LinkTimeoutError) as exc:
            await Elke27Client().async_link(
                sim.host,
                sim.port,
                access_code=LINK_API_ACCESS_CODE,
                passphrase=LINK_API_PASSPHRASE,
                client_identity={
                    "mn": SIM_IDENTITY.mn,
                    "sn": SIM_IDENTITY.sn,
                    "fwver": "1",
                    "hwver": "1",
                    "osver": "1",
                },
                total_timeout_s=1.0,
            )
    assert exc.value.phase == "api_link"
    assert exc.value.total_timeout_s == pytest.approx(1.0)
    assert "no API_LINK reply" in str(exc.value)


@pytest.mark.asyncio
async def test_kernel_link_timeout_sets_cancel_event(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[threading.Event] = []
    released = threading.Event()

    def _worker(_host: object, _port: object, **kwargs: object) -> E27LinkKeys:
        cancel = kwargs["cancel_event"]
        assert isinstance(cancel, threading.Event)
        seen.append(cancel)
        cancel.wait(5.0)
        released.set()
        raise E27LinkTimeout(phase="connect", total_timeout_s=0.3)

    monkeypatch.setattr(linking, "do_tcp_api_link", _worker)

    class _Creds:
        access_code = "1"
        passphrase = "2"

    with pytest.raises(E27LinkTimeout):
        await E27Kernel().link(
            {"host": "127.0.0.1", "port": 1},
            _identity(),
            _Creds(),
            deadline=LinkDeadline.from_duration(0.3),
        )
    assert seen[0].is_set()
    assert released.wait(2.0)


@pytest.mark.asyncio
async def test_kernel_link_raises_when_deadline_already_expired() -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(1.0, monotonic=clock.monotonic)
    clock.advance(5.0)

    class _Creds:
        access_code = "1"
        passphrase = "2"

    kernel = E27Kernel()
    with pytest.raises(E27LinkTimeout):
        await kernel.link(
            {"host": "127.0.0.1", "port": 1},
            _identity(),
            _Creds(),
            deadline=deadline,
        )


@pytest.mark.asyncio
async def test_async_link_honors_deadline_when_executor_saturated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from elke27_lib import kernel_loop as kernel_loop_mod
    from elke27_lib import link_deadline as link_deadline_mod

    monkeypatch.setattr(link_deadline_mod, "LINK_WAIT_SLICE_S", 0.05)
    monkeypatch.setattr(kernel_loop_mod.link_deadline, "LINK_WAIT_SLICE_S", 0.05)

    def block_link(_host: object, _port: object, **kwargs: object) -> E27LinkKeys:
        cancel = kwargs.get("cancel_event")
        if isinstance(cancel, threading.Event):
            cancel.wait(5.0)
        deadline = kwargs["deadline"]
        assert isinstance(deadline, LinkDeadline)
        raise E27LinkTimeout(
            phase="connect",
            total_timeout_s=deadline.total_timeout_s,
        )

    monkeypatch.setattr(linking, "do_tcp_api_link", block_link)
    hold = threading.Event()
    blocker_started = threading.Event()
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="e27-link-deadline"
    )
    loop = asyncio.get_running_loop()
    loop.set_default_executor(executor)

    def occupy() -> None:
        blocker_started.set()
        hold.wait(5.0)

    executor.submit(occupy)
    await asyncio.to_thread(blocker_started.wait, 2.0)
    client = Elke27Client()
    try:
        with pytest.raises(Elke27LinkTimeoutError) as exc:
            await client.async_link(
                "127.0.0.1",
                9,
                access_code="1",
                passphrase="2",
                client_identity={"mn": "222", "sn": "00000001"},
                total_timeout_s=0.05,
            )
        assert exc.value.phase == "connect"
        assert exc.value.total_timeout_s == pytest.approx(0.05)
    finally:
        hold.set()
        executor.shutdown(wait=True, cancel_futures=True)


@pytest.mark.asyncio
async def test_async_link_send_timeout_after_expiry_is_link_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = VirtualClock()
    deadline_holder: list[LinkDeadline] = []

    class _StallSend(ScriptedLinkSocket):
        def sendall(self, data: bytes) -> None:
            del data
            self.clock.advance(2.0)
            raise TimeoutError("send timed out")

    def patched_do_tcp(
        _host: object,
        _port: object,
        *,
        client_identity: E27Identity,
        access_code: str,
        passphrase: str,
        deadline: LinkDeadline,
        **_: object,
    ) -> E27LinkKeys:
        sock = _StallSend(clock=clock, recv_steps=[])
        return linking.perform_api_link(
            sock=sock,
            client_identity=client_identity,
            access_code=access_code,
            passphrase=passphrase,
            mn_for_hash=client_identity.mn,
            discovery_nonce=b"n",
            deadline=deadline,
        )

    monkeypatch.setattr(linking, "do_tcp_api_link", patched_do_tcp)
    real_from_duration = LinkDeadline.from_duration

    def patched_from_duration(
        total_timeout_s: float,
        *,
        monotonic: Any | None = None,
    ) -> LinkDeadline:
        if monotonic is None:
            monotonic = clock.monotonic
        built = real_from_duration(total_timeout_s, monotonic=monotonic)
        deadline_holder.clear()
        deadline_holder.append(built)
        return built

    monkeypatch.setattr(LinkDeadline, "from_duration", patched_from_duration)
    client = Elke27Client()
    with pytest.raises(Elke27LinkTimeoutError) as exc:
        await client.async_link(
            "127.0.0.1",
            1,
            access_code="a",
            passphrase="b",
            client_identity={"mn": "m", "sn": "s"},
            total_timeout_s=1.0,
        )
    assert exc.value.phase == "api_link"
    assert len(deadline_holder) == 1


def test_every_wait_and_send_within_slice_and_remaining(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = G8Clock()
    sock = G8Socket(clock=clock, deadline_expiry=2.0, recv_script=[("data", 0.75, G8_HELLO)])
    with pytest.raises(E27LinkTimeout) as exc:
        _g8_link(sock, clock, 2.0, monkeypatch)
    assert exc.value.phase == "api_link"
    assert clock.now == 2.0
    assert len(sock.sends) == 1
    _assert_g8_socket(sock)


def test_send_timeout_tracks_remaining_after_partial_nonce(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = G8Clock()
    sock = G8Socket(clock=clock, deadline_expiry=1.5, recv_script=[("data", 0.75, G8_HELLO)])
    with pytest.raises(E27LinkTimeout) as exc:
        _g8_link(sock, clock, 1.5, monkeypatch)
    assert exc.value.phase == "api_link"
    assert clock.now == 1.5
    assert sock.sends[0][0] == 0.75
    _assert_g8_socket(sock)


def test_cancel_set_before_send_skips_sendall() -> None:
    clock = G8Clock()
    sock = G8Socket(clock=clock, deadline_expiry=5.0)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(E27TransportError):
        linking.perform_api_link(
            sock=sock,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            mn_for_hash="m",
            discovery_nonce=b"n",
            deadline=LinkDeadline.from_duration(5.0, monotonic=clock.monotonic),
            cancel_event=cancel,
        )
    assert sock.sends == []


def test_cancel_during_api_link_wait_ends_within_one_slice() -> None:
    clock = G8Clock()
    cancel = threading.Event()
    sock = G8Socket(clock=clock, deadline_expiry=10.0, on_first_recv=cancel)
    with pytest.raises(E27TransportError):
        linking.perform_api_link(
            sock=sock,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            mn_for_hash="m",
            discovery_nonce=b"n",
            deadline=LinkDeadline.from_duration(10.0, monotonic=clock.monotonic),
            cancel_event=cancel,
        )
    assert clock.now == 1.0


def test_cancel_during_connect_poll_ends_within_one_slice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = G8Clock()
    cancel = threading.Event()
    sock = G8Socket(clock=clock, deadline_expiry=10.0, connect_errno=errno.EINPROGRESS)

    def _select(
        _r: object, _w: object, _x: object, timeout: float
    ) -> tuple[list[object], list[object], list[object]]:
        cancel.set()
        clock.now += timeout
        return [], [], []

    monkeypatch.setattr(linking.select, "select", _select)
    with pytest.raises(E27TransportError):
        _g8_link(sock, clock, 10.0, monkeypatch, cancel_event=cancel)
    assert clock.now == 1.0
    assert sock.closed is True


@pytest.mark.asyncio
async def test_connect_timeout_error_with_budget_left_is_connection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = G8Clock()
    sock = G8Socket(clock=clock, deadline_expiry=1e9, connect_raises=TimeoutError("os timeout"))
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    with pytest.raises(Elke27ConnectionError) as exc:
        await _await_link(Elke27Client(), total_timeout_s=5.0)
    assert not isinstance(exc.value, Elke27LinkTimeoutError)
    assert sock.recv_calls == 0


@pytest.mark.asyncio
async def test_default_total_is_literal_15_on_both_entry_points(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[float] = []
    _spy_link_kernel(monkeypatch, seen)
    await _await_link(Elke27Client())
    await Elke27Client().link({}, _identity(), object())
    assert seen == [15.0, 15.0]


@pytest.mark.parametrize("bad", [math.nan, math.inf, -1.0])
@pytest.mark.asyncio
async def test_non_finite_or_negative_total_rejected(
    monkeypatch: pytest.MonkeyPatch, bad: float
) -> None:
    seen: list[float] = []
    _spy_link_kernel(monkeypatch, seen)
    with pytest.raises(Elke27InvalidArgument):
        await _await_link(Elke27Client(), total_timeout_s=bad)
    assert seen == []


@pytest.mark.asyncio
async def test_new_keyword_emits_no_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    _spy_link_kernel(monkeypatch, [])
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await _await_link(Elke27Client(), total_timeout_s=3.0)
        await _await_link(Elke27Client())
    assert [w for w in caught if issubclass(w.category, DeprecationWarning)] == []


@pytest.mark.asyncio
async def test_both_keywords_raise_without_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float] = []
    _spy_link_kernel(monkeypatch, seen)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(Elke27InvalidArgument):
            await _await_link(Elke27Client(), timeout_s=2.0, total_timeout_s=2.0)
    assert [w for w in caught if issubclass(w.category, DeprecationWarning)] == []
    assert seen == []


@pytest.mark.asyncio
async def test_result_link_shim_warns_once_and_conflicts(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float] = []
    _spy_link_kernel(monkeypatch, seen)
    client = Elke27Client()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = await client.link({}, _identity(), object(), timeout_s=4.0)
    assert result.ok is True
    assert seen == [4.0]
    assert len([w for w in caught if issubclass(w.category, DeprecationWarning)]) == 1
    with warnings.catch_warnings(record=True) as caught2:
        warnings.simplefilter("always")
        conflict = await client.link({}, _identity(), object(), timeout_s=4.0, total_timeout_s=4.0)
    assert conflict.ok is False
    assert seen == [4.0]
    assert [w for w in caught2 if issubclass(w.category, DeprecationWarning)] == []


@pytest.mark.asyncio
async def test_link_timeout_error_is_caught_as_elke27_timeout_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _expire(
        _self: E27Kernel, _p: object, _i: object, _c: object, **_kw: object
    ) -> E27LinkKeys:
        raise E27LinkTimeout(phase="api_link", total_timeout_s=2.0, api_link_sent=True)

    monkeypatch.setattr(E27Kernel, "link", _expire)
    with pytest.raises(Elke27TimeoutError) as exc:
        await _await_link(Elke27Client(), total_timeout_s=2.0)
    assert isinstance(exc.value, Elke27LinkTimeoutError)


@pytest.mark.asyncio
async def test_connect_expiry_maps_on_both_public_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    def _make() -> G8Socket:
        return G8Socket(clock=G8Clock(), deadline_expiry=0.0, connect_errno=errno.EINPROGRESS)

    def _select(
        _r: object, _w: object, _x: object, timeout: float
    ) -> tuple[list[object], list[object], list[object]]:
        threading.Event().wait(timeout)
        return [], [], []

    monkeypatch.setattr(linking.select, "select", _select)
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: _make())
    with pytest.raises(Elke27LinkTimeoutError) as exc:
        await _await_link(Elke27Client(), total_timeout_s=0.25)
    assert exc.value.phase == "connect"
    result = await Elke27Client().link(
        {"host": "127.0.0.1", "port": 9},
        _identity(),
        _LinkCreds(),
        total_timeout_s=0.25,
    )
    assert result.ok is False
    assert isinstance(result.error, E27LinkTimeout)
    assert result.error.phase == "connect"


class _HungRecvSocket(ScriptedLinkSocket):
    def __init__(self, *, replies: list[bytes], release: threading.Event) -> None:
        super().__init__(clock=VirtualClock())
        self._replies = list(replies)
        self._release = release

    def recv(self, _n: int) -> bytes:
        if self._replies:
            return self._replies.pop(0)
        self._release.wait(5.0)
        raise TimeoutError


async def _link_until_backstop(
    monkeypatch: pytest.MonkeyPatch, replies: list[bytes]
) -> E27LinkTimeout:
    release = threading.Event()
    sock = _HungRecvSocket(replies=replies, release=release)
    monkeypatch.setattr(link_deadline, "LINK_WAIT_SLICE_S", 0.1)
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    try:
        with pytest.raises(E27LinkTimeout) as exc:
            await E27Kernel().link(
                {"host": "127.0.0.1", "port": 1},
                _identity(),
                _LinkCreds(),
                deadline=LinkDeadline.from_duration(0.2),
            )
    finally:
        release.set()
    return exc.value


@pytest.mark.asyncio
async def test_backstop_reports_discovery_when_worker_hangs_in_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    err = await _link_until_backstop(monkeypatch, [])
    assert err.phase == "discovery"
    assert err.api_link_sent is False


@pytest.mark.asyncio
async def test_backstop_reports_api_link_sent_when_worker_hangs_awaiting_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    err = await _link_until_backstop(monkeypatch, [HELLO])
    assert err.phase == "api_link"
    assert err.api_link_sent is True
    assert "no API_LINK reply" in str(err)


def test_next_wait_reads_clock_once_and_returns_remaining_from_that_read() -> None:
    reads: list[float] = []

    def _stepping() -> float:
        value = 0.3 * len(reads)
        reads.append(value)
        return value

    deadline = LinkDeadline(total_timeout_s=1.0, expiry=1.0, _monotonic=_stepping)
    reads.clear()
    wait = deadline.next_wait("connect")
    assert len(reads) == 1
    assert wait == pytest.approx(1.0)


def test_do_tcp_api_link_at_exact_expiry_skips_connect_ex(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(1.0, monotonic=clock.monotonic)
    clock.advance(1.0)
    calls: list[str] = []

    class _AtExpirySock(ScriptedLinkSocket):
        def connect_ex(self, _address: object) -> int:
            calls.append("connect_ex")
            return 0

    sock = _AtExpirySock(clock=clock, connect_errno=0)
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    with pytest.raises(E27LinkTimeout) as exc:
        linking.do_tcp_api_link(
            "127.0.0.1",
            1,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            deadline=deadline,
        )
    assert exc.value.phase == "connect"
    assert calls == []


@pytest.mark.asyncio
async def test_result_link_deprecation_points_at_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        linking,
        "do_tcp_api_link",
        lambda *_a, **_k: E27LinkKeys("a", "b", "c"),
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await Elke27Client().link(
            {"host": "127.0.0.1", "port": 1},
            _identity(),
            _LinkCreds(),
            timeout_s=9.0,
        )
    dep = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(dep) == 1
    assert dep[0].filename.endswith("test_async_link_deadline.py")
    lines, start = inspect.getsourcelines(test_result_link_deprecation_points_at_caller)
    await_line = start + next(
        i for i, line in enumerate(lines) if "await Elke27Client().link" in line
    )
    timeout_line = start + next(i for i, line in enumerate(lines) if "timeout_s=9.0" in line)
    assert await_line <= dep[0].lineno <= timeout_line
