"""``close()`` wins over a ``connect()`` in flight (#90), through public seams only.

``Session`` runs for real against a fake socket (``session_mod.socket.socket``) and a
fake HELLO (``session_mod.perform_hello``). A fake socket's blocking ``connect`` and
``recv``, and the fake HELLO, wake only when the socket is shut down, so a ``close()``
that does not reach the connecting socket shows up as a timeout.
"""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import pytest

from elke27_lib import linking_thread as linking
from elke27_lib import session_thread as session_mod
from elke27_lib.errors import E27ErrorContext, E27ProtocolError
from elke27_lib.events import ConnectionStateChanged, Event
from elke27_lib.kernel_loop import E27Kernel, KernelError
from test.helpers.keepalive_link import IDENTITY, KEYS, until

ACTIVE = session_mod.SessionState.ACTIVE
DISCONNECTED = session_mod.SessionState.DISCONNECTED
ABORT_DEADLINE_S = 1.0
FAKE_BLOCK_S = 5.0


@dataclass(frozen=True)
class _Keys:
    session_id: int = 7
    session_key_hex: str = "aa" * 16
    hmac_key_hex: str = "bb" * 20


class _FakeSocket:
    """A socket whose ``connect``, ``recv`` and fake HELLO block until it is shut down.

    As with a real socket, ``close()`` alone does not wake a blocked call, and
    ``settimeout`` fails with EBADF only once the socket is closed.
    """

    def __init__(
        self,
        *,
        block_connect: bool = False,
        block_hello: bool = False,
        on_connect: Callable[[], None] | None = None,
    ) -> None:
        self.block_connect = block_connect
        self.block_hello = block_hello
        self.on_connect = on_connect
        self.on_settimeout: Callable[[float | None], None] | None = None
        self.after_settimeout: Callable[[float | None], None] | None = None
        self.connect_calls = 0
        self.connect_entered = threading.Event()
        self.hello_entered = threading.Event()
        self.shut = threading.Event()
        self.closed = threading.Event()
        self.timeout: float | None = None

    def settimeout(self, timeout: float | None) -> None:
        if self.on_settimeout is not None:
            self.on_settimeout(timeout)
        if self.closed.is_set():
            raise OSError(errno.EBADF, "Bad file descriptor")
        self.timeout = timeout
        if self.after_settimeout is not None:
            self.after_settimeout(timeout)

    def connect(self, _addr: tuple[str, int]) -> None:
        self.connect_calls += 1
        self.connect_entered.set()
        if self.on_connect is not None:
            self.on_connect()
        if self.block_connect and self.shut.wait(timeout=FAKE_BLOCK_S):
            raise OSError(errno.EBADF, "Bad file descriptor")

    def shutdown(self, _how: int) -> None:
        self.shut.set()

    def close(self) -> None:
        self.closed.set()

    def sendall(self, _data: bytes) -> None:
        return None

    def recv(self, _max_bytes: int) -> bytes:
        if self.shut.wait(timeout=self.timeout or 0.05):
            raise OSError(errno.EBADF, "Bad file descriptor")
        raise TimeoutError


@dataclass
class _Fakes:
    sockets: list[_FakeSocket]
    hello_error: Callable[[], Exception] | None = None
    on_hello: Callable[[], None] | None = None
    hello_calls: list[_FakeSocket] = field(default_factory=lambda: [])
    on_socket: Callable[[], None] | None = None

    def socket(self, *_args: Any, **_kwargs: Any) -> _FakeSocket:
        if self.on_socket is not None:
            self.on_socket()
        return self.sockets.pop(0)

    def perform_hello(self, *, sock: _FakeSocket, **_kwargs: Any) -> _Keys:
        self.hello_calls.append(sock)
        sock.hello_entered.set()
        if self.on_hello is not None:
            self.on_hello()
        if sock.block_hello and sock.shut.wait(timeout=FAKE_BLOCK_S):
            raise self.hello_error() if self.hello_error is not None else OSError(errno.EBADF, "x")
        return _Keys()


def _install(monkeypatch: pytest.MonkeyPatch, *sockets: _FakeSocket) -> _Fakes:
    fakes = _Fakes(sockets=list(sockets))
    monkeypatch.setattr(session_mod.socket, "socket", fakes.socket)
    monkeypatch.setattr(session_mod, "perform_hello", fakes.perform_hello)
    return fakes


def _config() -> session_mod.SessionConfig:
    return session_mod.SessionConfig(
        host="192.0.2.1",
        io_timeout_s=0.05,
        keepalive_enabled=False,
        auto_receive_thread_fallback=True,
    )


@dataclass
class _Run:
    session: session_mod.Session
    connected: list[session_mod.SessionInfo] = field(default_factory=lambda: [])
    error: BaseException | None = None
    info: session_mod.SessionInfo | None = None


def _session() -> _Run:
    s = session_mod.Session(
        _config(),
        client_identity=linking.E27Identity("mn", "sn", "fw", "hw", "os"),
        link_key_hex="cc" * 16,
    )
    run = _Run(session=s)
    s.on_connected = run.connected.append
    s.on_message = lambda _obj: None
    return run


def _connect(run: _Run) -> None:
    try:
        run.info = run.session.connect()
    except (session_mod.SessionError, OSError) as exc:
        run.error = exc


def _start_connect(run: _Run) -> threading.Thread:
    t = threading.Thread(target=_connect, args=(run,), name="test-connect", daemon=True)
    t.start()
    return t


def _recv_threads() -> set[threading.Thread]:
    return {t for t in threading.enumerate() if t.name == "e27-recv" and t.is_alive()}


def _assert_aborted(run: _Run, sock: _FakeSocket, before: set[threading.Thread]) -> None:
    assert isinstance(run.error, session_mod.SessionClosedError)
    assert isinstance(run.error, session_mod.SessionIOError)
    assert run.session.state is DISCONNECTED
    assert run.session.sock is None
    assert run.session.info is None
    assert sock.closed.is_set()
    assert run.connected == []
    assert _recv_threads() <= before


def test_close_during_tcp_connect_aborts_the_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    sock = _FakeSocket(block_connect=True)
    fakes = _install(monkeypatch, sock)
    before = _recv_threads()
    run = _session()
    t = _start_connect(run)
    assert sock.connect_entered.wait(timeout=2.0)
    run.session.close()
    t.join(timeout=ABORT_DEADLINE_S)
    assert not t.is_alive()
    _assert_aborted(run, sock, before)
    assert fakes.hello_calls == []


@pytest.mark.parametrize(
    "hello_error",
    [
        lambda: OSError(errno.EBADF, "Bad file descriptor"),
        lambda: E27ProtocolError("hello read failed", context=E27ErrorContext(phase="hello_recv")),
    ],
    ids=["oserror", "e27error"],
)
def test_close_during_hello_aborts_the_connect(
    monkeypatch: pytest.MonkeyPatch, hello_error: Callable[[], Exception]
) -> None:
    sock = _FakeSocket(block_hello=True)
    fakes = _install(monkeypatch, sock)
    fakes.hello_error = hello_error
    before = _recv_threads()
    run = _session()
    disconnects: list[Exception | None] = []
    run.session.on_disconnected = disconnects.append
    t = _start_connect(run)
    assert sock.hello_entered.wait(timeout=2.0)
    run.session.close()
    t.join(timeout=ABORT_DEADLINE_S)
    assert not t.is_alive()
    _assert_aborted(run, sock, before)
    assert disconnects == []


def test_close_at_the_last_commit_point_never_makes_the_session_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = _FakeSocket()
    fakes = _install(monkeypatch, sock)
    before = _recv_threads()
    run = _session()
    states: list[session_mod.SessionState] = []

    def _close_then_return() -> None:
        run.session.close()
        states.append(run.session.state)

    fakes.on_hello = _close_then_return
    _connect(run)
    states.append(run.session.state)
    _assert_aborted(run, sock, before)
    assert ACTIVE not in states
    assert run.info is None


def test_close_from_on_connected_raises_and_leaves_no_receiver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = _FakeSocket()
    _install(monkeypatch, sock)
    before = _recv_threads()
    run = _session()
    states: list[session_mod.SessionState] = []

    def _close_from_callback(info: session_mod.SessionInfo) -> None:
        run.connected.append(info)
        states.append(run.session.state)
        run.session.close()

    run.session.on_connected = _close_from_callback
    _connect(run)
    assert isinstance(run.error, session_mod.SessionClosedError)
    assert run.info is None
    assert states == [ACTIVE]
    assert len(run.connected) == 1
    assert run.session.state is DISCONNECTED
    assert run.session.sock is None
    assert sock.closed.is_set()
    assert _recv_threads() <= before


def test_close_before_the_socket_is_published_never_connects_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = _FakeSocket()
    fakes = _install(monkeypatch, sock)
    before = _recv_threads()
    run = _session()
    fakes.on_socket = run.session.close
    _connect(run)
    _assert_aborted(run, sock, before)
    assert sock.connect_calls == 0
    assert fakes.hello_calls == []


def test_close_after_tcp_connect_never_starts_hello(monkeypatch: pytest.MonkeyPatch) -> None:
    before = _recv_threads()
    run = _session()
    sock = _FakeSocket()
    io_timeout_s = run.session.cfg.io_timeout_s

    def _close_after_io_timeout(timeout: float | None) -> None:
        if timeout == io_timeout_s and sock.connect_calls == 1 and not sock.closed.is_set():
            run.session.close()

    sock.after_settimeout = _close_after_io_timeout
    fakes = _install(monkeypatch, sock)
    _connect(run)
    _assert_aborted(run, sock, before)
    assert sock.connect_calls == 1
    assert sock.timeout == io_timeout_s
    assert fakes.hello_calls == []


def test_close_between_tcp_connect_and_settimeout_aborts_the_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _recv_threads()
    run = _session()
    sock = _FakeSocket()
    io_timeout_s = run.session.cfg.io_timeout_s

    def _close_before_io_timeout(timeout: float | None) -> None:
        if timeout == io_timeout_s and sock.connect_calls == 1 and not sock.closed.is_set():
            run.session.close()

    sock.on_settimeout = _close_before_io_timeout
    fakes = _install(monkeypatch, sock)
    _connect(run)
    _assert_aborted(run, sock, before)
    assert sock.connect_calls == 1
    assert fakes.hello_calls == []


def test_a_settimeout_oserror_without_a_close_tears_down_like_a_connect_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = _session()
    sock = _FakeSocket()
    io_timeout_s = run.session.cfg.io_timeout_s
    err = OSError(errno.EINVAL, "Invalid argument")

    def _fail_io_timeout(timeout: float | None) -> None:
        if timeout == io_timeout_s:
            raise err

    sock.on_settimeout = _fail_io_timeout
    fakes = _install(monkeypatch, sock)
    _connect(run)
    assert isinstance(run.error, session_mod.SessionIOError)
    assert not isinstance(run.error, session_mod.SessionClosedError)
    assert run.error.__cause__ is err
    assert run.session.last_error is err
    assert run.session.state is DISCONNECTED
    assert run.session.sock is None
    assert sock.closed.is_set()
    assert fakes.hello_calls == []
    assert run.connected == []


def test_a_connect_after_an_aborted_connect_reaches_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _FakeSocket(block_connect=True)
    second = _FakeSocket()
    _install(monkeypatch, first, second)
    run = _session()
    t = _start_connect(run)
    assert first.connect_entered.wait(timeout=2.0)
    run.session.close()
    t.join(timeout=ABORT_DEADLINE_S)
    assert isinstance(run.error, session_mod.SessionClosedError)
    run.error = None
    _connect(run)
    try:
        assert run.error is None
        assert run.session.state is ACTIVE
        assert run.session.sock is second
        assert run.connected == [run.info]
    finally:
        run.session.close()
    assert second.closed.is_set()


def test_a_hello_oserror_without_a_close_tears_the_session_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = _FakeSocket()
    fakes = _install(monkeypatch, sock)
    err = OSError(errno.ECONNRESET, "Connection reset by peer")

    def _raise() -> None:
        raise err

    fakes.on_hello = _raise
    run = _session()
    _connect(run)
    assert isinstance(run.error, session_mod.SessionIOError)
    assert not isinstance(run.error, session_mod.SessionClosedError)
    assert run.error.__cause__ is err
    assert run.session.state is DISCONNECTED
    assert run.session.sock is None
    assert sock.closed.is_set()
    assert run.session.last_error is err
    assert run.connected == []


def test_close_raises_when_the_lifecycle_lock_stays_held() -> None:
    shared = threading.Lock()
    s = session_mod.Session(
        _config(),
        client_identity=linking.E27Identity("mn", "sn", "fw", "hw", "os"),
        link_key_hex="cc" * 16,
        lifecycle_lock=shared,
        lifecycle_lock_timeout_s=0.05,
    )
    assert shared.acquire(timeout=1.0)
    try:
        with pytest.raises(session_mod.SessionError, match="lifecycle lock contention timed out"):
            s.close()
    finally:
        shared.release()
    s.close()
    assert s.state is DISCONNECTED


class _HeldLock:
    """A lifecycle lock held elsewhere for good: it records each wait asked of it."""

    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def acquire(self, *, timeout: float) -> bool:
        self.timeouts.append(timeout)
        return False

    def release(self) -> None:
        raise AssertionError("release() without a successful acquire()")


def test_close_waits_the_configured_lifecycle_lock_timeout() -> None:
    lock = _HeldLock()
    s = session_mod.Session(
        _config(),
        client_identity=linking.E27Identity("mn", "sn", "fw", "hw", "os"),
        link_key_hex="cc" * 16,
        lifecycle_lock=cast(threading.Lock, lock),
        lifecycle_lock_timeout_s=0.05,
    )
    with pytest.raises(session_mod.SessionError, match="lifecycle lock contention timed out"):
        s.close()
    assert lock.timeouts == [0.05]


def test_close_waits_the_default_lifecycle_lock_timeout() -> None:
    lock = _HeldLock()
    s = session_mod.Session(
        _config(),
        client_identity=linking.E27Identity("mn", "sn", "fw", "hw", "os"),
        link_key_hex="cc" * 16,
        lifecycle_lock=cast(threading.Lock, lock),
    )
    with pytest.raises(session_mod.SessionError, match="lifecycle lock contention timed out"):
        s.close()
    assert lock.timeouts == [5.0]


def _kernel(monkeypatch: pytest.MonkeyPatch) -> tuple[E27Kernel, list[tuple[bool, str | None]]]:
    kernel = E27Kernel(skip_connect_bootstrap=True)
    monkeypatch.setattr(kernel, "load_features_blocking", lambda _modules=None: None)
    seen: list[tuple[bool, str | None]] = []

    def _record(evt: Event) -> None:
        assert isinstance(evt, ConnectionStateChanged)
        seen.append((evt.connected, evt.reason))

    kernel.subscribe(_record, kinds=[ConnectionStateChanged.KIND])
    return kernel, seen


def _kernel_connect(kernel: E27Kernel) -> asyncio.Task[session_mod.SessionState]:
    return asyncio.create_task(
        kernel.connect(KEYS, client_identity=IDENTITY, session_config=_config())
    )


@pytest.mark.asyncio
async def test_kernel_close_aborts_a_connect_blocked_in_hello(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = _FakeSocket(block_hello=True)
    _install(monkeypatch, sock)
    kernel, events = _kernel(monkeypatch)
    connecting = _kernel_connect(kernel)
    await until(sock.hello_entered.is_set)
    await kernel.close()
    await until(sock.closed.is_set, timeout_s=ABORT_DEADLINE_S)
    with pytest.raises(KernelError, match="closed or superseded") as raised:
        await connecting
    assert isinstance(raised.value.__cause__, session_mod.SessionClosedError)
    assert kernel.state.panel.connected is False
    assert events == []


@pytest.mark.asyncio
async def test_kernel_superseding_connect_aborts_a_connect_blocked_in_hello(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _FakeSocket(block_hello=True)
    second = _FakeSocket()
    _install(monkeypatch, first, second)
    kernel, events = _kernel(monkeypatch)
    connecting = _kernel_connect(kernel)
    await until(first.hello_entered.is_set)
    newer = _kernel_connect(kernel)
    await until(first.closed.is_set, timeout_s=ABORT_DEADLINE_S)
    with pytest.raises(KernelError, match="closed or superseded"):
        await connecting
    assert await newer is ACTIVE
    assert kernel.state.panel.connected is True
    assert events == [(True, None)]
    await kernel.close()
    assert second.closed.is_set()


@pytest.mark.asyncio
async def test_kernel_cancelled_connect_closes_its_session_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sock = _FakeSocket(block_hello=True)
    _install(monkeypatch, sock)
    kernel, events = _kernel(monkeypatch)
    connecting = _kernel_connect(kernel)
    await until(sock.hello_entered.is_set)
    connecting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await connecting
    await until(sock.closed.is_set, timeout_s=ABORT_DEADLINE_S)
    assert kernel.state.panel.connected is False
    assert events == []
    await kernel.close()


@pytest.mark.parametrize("disable", ["nothing", "auto_receive", "on_message"])
def test_connect_starts_a_receiver_only_when_auto_receive_is_on(
    monkeypatch: pytest.MonkeyPatch, disable: str
) -> None:
    sock = _FakeSocket()
    _install(monkeypatch, sock)
    before = _recv_threads()
    run = _session()
    if disable == "auto_receive":
        run.session.cfg = dataclasses.replace(run.session.cfg, auto_receive=False)
    elif disable == "on_message":
        run.session.on_message = None
    _connect(run)
    try:
        assert run.error is None
        assert run.session.state is ACTIVE
        if disable == "nothing":
            assert _recv_threads() - before
        else:
            assert _recv_threads() <= before
    finally:
        run.session.close()
