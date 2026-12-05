from __future__ import annotations

import asyncio
import errno
import select
import socket
import threading
import warnings
from dataclasses import dataclass, field
from typing import Any

import pytest

from elke27_lib import (
    Elke27AuthError,
    Elke27Client,
    Elke27InvalidArgument,
    Elke27LinkTimeoutError,
)
from elke27_lib import linking_thread as linking
from elke27_lib.errors import E27AuthFailed, E27LinkTimeout, InvalidCredentials
from elke27_lib.kernel_loop import E27Kernel, KernelError
from elke27_lib.link_deadline import DEFAULT_LINK_TOTAL_TIMEOUT_S, LinkDeadline
from elke27_lib.linking_thread import E27Identity, E27LinkKeys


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
    sent: list[bytes] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)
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
            return self.connect_errno
        return 0

    def getsockopt(self, _level: int, optname: int) -> int:
        if optname == socket.SO_ERROR:
            return 0
        raise OSError("unexpected getsockopt")

    def recv(self, _n: int) -> bytes:
        if not self.recv_steps:
            self.clock.advance(1.0)
            raise TimeoutError
        step = self.recv_steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, (int, float)):
            self.clock.advance(float(step))
            raise TimeoutError
        return step

    def sendall(self, data: bytes) -> None:
        del data
        self.clock.advance(self.send_delay)

    def close(self) -> None:
        return None


def _identity() -> E27Identity:
    return E27Identity(mn="m", sn="s", fwver="1", hwver="1", osver="1")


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
    assert clock.now <= 3.0 + 1.0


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


def test_refused_non_blocking_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = VirtualClock()
    deadline = LinkDeadline.from_duration(3.0, monotonic=clock.monotonic)
    sock = ScriptedLinkSocket(clock=clock, connect_errno=errno.ECONNREFUSED)
    monkeypatch.setattr(linking.socket, "socket", lambda *_a, **_k: sock)
    with pytest.raises(linking.E27TransportError):
        linking.do_tcp_api_link(
            "127.0.0.1",
            9,
            client_identity=_identity(),
            access_code="a",
            passphrase="b",
            deadline=deadline,
        )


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
    client = Elke27Client()

    def _hang(**kwargs: Any) -> E27LinkKeys:
        cancel = kwargs.get("cancel_event")
        deadline = kwargs["deadline"]
        while True:
            if cancel is not None and cancel.is_set():
                raise linking.E27TransportError("stopped")
            if deadline.remaining() <= 0:
                raise E27LinkTimeout(phase="connect", total_timeout_s=deadline.total_timeout_s)
            if cancel is not None:
                cancel.wait(0.02)
            else:
                threading.Event().wait(0.02)

    monkeypatch.setattr(linking, "do_tcp_api_link", lambda *_a, **kw: _hang(**kw))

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
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_result_link_passes_total_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Elke27Client()
    seen: list[float | None] = []

    async def _fake_link(
        _self: E27Kernel, _panel: object, _identity: object, _creds: object, **kwargs: object
    ) -> E27LinkKeys:
        value = kwargs.get("total_timeout_s")
        seen.append(float(value) if value is not None else None)
        return E27LinkKeys("t", "k", "h")

    monkeypatch.setattr(E27Kernel, "link", _fake_link)
    await client.link({}, _identity(), object(), total_timeout_s=12.5)
    assert seen == [12.5]


def test_loopback_silent_link_respects_deadline() -> None:
    stop = threading.Event()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    host, port = listener.getsockname()

    def _serve() -> None:
        conn, _addr = listener.accept()
        with conn:
            conn.sendall(b'{"ELKWC2017":"Hello","nonce":"simnonce"}')
            while not stop.is_set():
                readable, _, _ = select.select([conn], [], [], 0.2)
                if not readable:
                    continue
                if not conn.recv(4096):
                    break

    worker = threading.Thread(target=_serve, name="silent-link-srv", daemon=True)
    worker.start()
    try:
        identity = E27Identity(mn="0222", sn="001122334455", fwver="1.0", hwver="1.0", osver="1.0")
        with pytest.raises(E27LinkTimeout):
            linking.do_tcp_api_link(
                host,
                port,
                client_identity=identity,
                access_code="1111",
                passphrase="dummy",
                deadline=LinkDeadline.from_duration(1.5),
            )
    finally:
        stop.set()
        listener.close()
        worker.join(timeout=2.0)
