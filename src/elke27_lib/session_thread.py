"""
E27 Session (DDR-0034 / Option A)

Responsibilities:
- Own the TCP socket lifecycle.
- Perform HELLO after connect to obtain session keys.
- Provide a robust framed receive pump using framing.DeframeState + framing.deframe_feed(state, chunk).
- Encrypt+frame outbound schema-0 payloads; deframe+decrypt inbound schema-0 payloads.
- Surface inbound decrypted JSON objects as events (callbacks) or via recv_json().

Non-responsibilities (explicit):
- API_LINK / linking (belongs to provisioning/installer flow).
- Deciding whether/when to AUTHENTICATE (privilege escalation is application-driven).
- Driving application workflows/sequences beyond send/recv primitives.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import select
import socket
import threading
import time
from collections import deque
from collections.abc import Callable, Container, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, cast

from . import linking_thread as linking
from .errors import E27Error
from .framing_loop import DeframeState, deframe_feed, frame_build
from .hello_thread import perform_hello
from .outbound_loop import OutboundItem, OutboundPriority, OutboundQueue
from .presentation_loop import decrypt_schema0_envelope, encrypt_schema0_envelope

logger = logging.getLogger(__name__)

_LIFECYCLE_LOCK_TIMEOUT_S = 5.0


def _close_socket(sock: socket.socket) -> None:
    """Close ``sock``, ignoring an ``OSError`` from a socket that is already gone."""
    with contextlib.suppress(OSError):
        sock.close()


def is_authenticate_message(obj: Mapping[str, Any]) -> bool:
    """True for any authenticate request or reply (top-level or control.authenticate)."""
    if "authenticate" in obj:
        return True
    control = obj.get("control")
    return isinstance(control, Mapping) and "authenticate" in control


@dataclass(frozen=True)
class SessionConfig:
    host: str
    port: int = 2101  # Mitch preference: non-TLS port 2101
    connect_timeout_s: float = 5.0
    io_timeout_s: float = 0.5  # socket read timeout (pump cadence)
    hello_timeout_s: float = 5.0  # overall HELLO timeout
    recv_max_bytes: int = 4096  # per socket recv() call
    protocol_default: int = 0x80  # default protocol byte for schema-0 encrypted frames
    wire_log: bool = False  # enable raw RX/TX hex dump logging
    keepalive_enabled: bool = True
    # Probe after this long without any inbound traffic from the panel.
    keepalive_interval_s: float = 30.0
    # How long to wait for the probe reply before declaring the link dead.
    keepalive_timeout_s: float = 5.0
    # Missed probes (with no other inbound traffic) before disconnecting.
    keepalive_max_missed: int = 2
    auto_receive: bool = True  # start background receive loop when on_message is set
    auto_receive_thread_fallback: bool = False  # allow dedicated thread when no event loop exists
    io_write_timeout_s: float = 5.0  # monotonic send deadline (longer than read cadence)


@dataclass(frozen=True)
class SessionInfo:
    session_id: int
    # Secrets: kept out of repr()/str().
    session_key_hex: str = field(repr=False)
    session_hmac_hex: str = field(repr=False)


class SessionState(StrEnum):
    """Internal connection lifecycle states.

    This is intentionally mechanical and policy-free.
    """

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    HELLO = "hello"
    ACTIVE = "active"


class SessionError(RuntimeError):
    """Base exception for Session failures."""


class SessionNotReadyError(SessionError):
    """Raised when an operation requires an ACTIVE session."""


class SessionIOError(SessionError):
    """Raised when the underlying transport fails."""


class SessionClosedError(SessionIOError):
    """Raised by ``connect()`` when ``close()`` aborted it before the session was ACTIVE."""


class SessionProtocolError(SessionError):
    """Raised when framing/crypto/JSON decoding fails."""


class Session:
    """
    Minimal E27 session connection.

    Typical usage:
        s = Session(cfg, client_identity=client_identity, link_key_hex="...")
        s.connect()          # performs HELLO and becomes ready
        s.send_json({...})   # application sends requests (including authenticate if desired)
        obj = s.recv_json()  # or call s.pump_once() to dispatch via callback

    ``on_rx`` (optional) is called on the receiving thread for every decoded
    inbound JSON object, before the message is handed to the bound event loop
    with ``call_soon_threadsafe``. The kernel uses it as its keepalive liveness
    source so event-loop latency cannot hide traffic that already arrived (#149).
    It must be cheap and must not raise.
    """

    cfg: SessionConfig
    client_identity: linking.E27Identity
    link_key_hex: str
    _tx_envelope_seq: int
    _last_rx_at: float
    _last_tx_at: float
    _last_exchange_at: float
    _rx_count: int
    _recv_lock: threading.Lock
    _send_lock: threading.Lock
    _disconnect_lock: threading.Lock
    _disconnect_handled: bool
    _lifecycle_lock: threading.Lock
    _lifecycle_lock_timeout_s: float
    _close_epoch: int
    _connecting_sock: socket.socket | None

    def __init__(
        self,
        cfg: SessionConfig,
        *,
        client_identity: linking.E27Identity,
        link_key_hex: str,
        lifecycle_lock: threading.Lock | None = None,
        lifecycle_lock_timeout_s: float = _LIFECYCLE_LOCK_TIMEOUT_S,
    ) -> None:
        """``lifecycle_lock`` and ``lifecycle_lock_timeout_s`` set the lock that orders
        ``close()`` against ``connect()`` and how long either waits for it before
        raising ``SessionError``; by default each session has its own lock.
        """
        self.cfg = cfg
        self.client_identity = client_identity
        self.link_key_hex = link_key_hex
        # Seqs whose frames must never be hex-dumped (raw pass-through, decision 34).
        self.wire_log_suppress_seqs: Container[int] = frozenset()

        self.sock: socket.socket | None = None
        self._deframe_state: DeframeState | None = None
        self._pending_frames: deque[bytes] = deque()

        self.info: SessionInfo | None = None

        self.state: SessionState = SessionState.DISCONNECTED
        self.last_error: Exception | None = None
        self._closing = False
        self._disconnect_handled = False

        self._tx_envelope_seq = 1
        self._last_rx_envelope_seq: int | None = None
        # Non-increasing inbound envelope seqs seen this session (warn-only).
        self._rx_seq_regressions: int = 0
        self._last_rx_json_seq: int | None = None
        self._last_rx_json_keys: tuple[str, ...] | None = None
        self._last_rx_json_domain: str | None = None
        self._last_tx_json_seq: int | None = None
        self._last_tx_json_keys: tuple[str, ...] | None = None
        self._last_tx_json_domain: str | None = None
        now = time.monotonic()
        self._last_rx_at = now
        self._last_tx_at = now
        self._last_exchange_at = now
        self._rx_count = 0
        self._recv_thread: threading.Thread | None = None
        self._recv_stop: threading.Event | None = None
        self._recv_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._disconnect_lock = threading.Lock()
        self._lifecycle_lock = lifecycle_lock if lifecycle_lock is not None else threading.Lock()
        self._lifecycle_lock_timeout_s = float(lifecycle_lock_timeout_s)
        self._close_epoch = 0
        self._connecting_sock = None
        self._loop_ref: asyncio.AbstractEventLoop | None = None
        self._loop_thread_id: int | None = None
        self._outbound: OutboundQueue | None = None

        # Event hooks (optional)
        self.on_connected: Callable[[SessionInfo], None] | None = None
        self.on_message: Callable[[dict[str, Any]], None] | None = None
        self.on_disconnected: Callable[[Exception | None], None] | None = None
        self.on_idle: Callable[[], None] | None = None
        self.on_rx: Callable[[], None] | None = None
        self._recv_join_thread: threading.Thread | None = None

    def _running_loop_is_bound(self) -> bool:
        """True when close/teardown runs on the thread Session.bind_loop used."""
        if self._loop_ref is None or self._loop_thread_id is None:
            return False
        return threading.get_ident() == self._loop_thread_id

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop_ref = loop
        self._loop_thread_id = threading.get_ident()

    def _invoke_on_loop(self, fn: Callable[..., Any], /, *args: Any) -> None:
        loop = self._loop_ref
        if loop is None:
            fn(*args)
            return
        try:
            loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:
            return

    def _deliver_message(self, obj: dict[str, Any]) -> None:
        cb = self.on_message
        if cb is None:
            return
        self._invoke_on_loop(cb, obj)

    def _notify_idle(self) -> None:
        cb = self.on_idle
        if cb is None:
            return
        self._invoke_on_loop(cb)

    def _notify_disconnected(self, err: Exception | None) -> None:
        cb = self.on_disconnected
        if cb is None:
            return
        self._invoke_on_loop(cb, err)

    # --------------------------
    # Connection lifecycle
    # --------------------------

    @contextlib.contextmanager
    def _lifecycle(self) -> Iterator[None]:
        """Hold the lifecycle lock that orders ``close()`` against ``connect()``."""
        if not self._lifecycle_lock.acquire(timeout=self._lifecycle_lock_timeout_s):
            raise SessionError("Session lifecycle lock contention timed out.")
        try:
            yield
        finally:
            self._lifecycle_lock.release()

    def _close_epoch_moved(self, epoch: int) -> bool:
        """True when ``close()`` ran since a ``connect()`` read ``epoch``."""
        with self._lifecycle():
            return self._close_epoch != epoch

    def _release_connecting_sock(self, s: socket.socket) -> None:
        """Stop offering ``s`` to ``close()`` once its ``connect()`` is over."""
        with self._lifecycle():
            if self._connecting_sock is s:
                self._connecting_sock = None

    def _closed_during_connect(self, s: socket.socket) -> SessionClosedError:
        """Close ``s``, leave the session DISCONNECTED and return the abort error."""
        _close_socket(s)
        self.sock = None
        self._deframe_state = None
        self.state = SessionState.DISCONNECTED
        return SessionClosedError(
            f"Session to {self.cfg.host}:{self.cfg.port} was closed during connect()."
        )

    def connect(self) -> SessionInfo:
        """
        Connect TCP and perform HELLO to obtain session keys.

        A ``close()`` from another thread wins over this call while it is in
        flight. ``close()`` shuts the connecting socket, which ends a pending TCP
        connect or HELLO read, and ``connect()`` raises ``SessionClosedError``
        (a ``SessionIOError``) with the session DISCONNECTED and ``sock`` None,
        without calling ``on_connected`` or starting the receiver. A ``close()``
        that lands after the session became ACTIVE but before this call returns,
        including one made from ``on_connected``, also makes it raise
        ``SessionClosedError``: the receiver is started only under the lifecycle
        lock while no ``close()`` has run, so no receiver outlives that close.
        Only a ``close()`` that runs after this call began counts, so a later
        ``connect()`` on the same session runs normally.
        """
        if self.state is not SessionState.DISCONNECTED:
            # Mechanical safety: connect() is intended to establish a new session.
            self.close()

        with self._lifecycle():
            epoch = self._close_epoch
        self.last_error = None
        self._disconnect_handled = False
        self.state = SessionState.CONNECTING

        logger.info("E27 Session connecting to %s:%s", self.cfg.host, self.cfg.port)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        with self._lifecycle():
            still_open = self._close_epoch == epoch
            if still_open:
                self._connecting_sock = s
        if not still_open:
            raise self._closed_during_connect(s)
        try:
            return self._connect_and_hello(s, epoch)
        finally:
            self._release_connecting_sock(s)

    def _connect_and_hello(self, s: socket.socket, epoch: int) -> SessionInfo:
        """Run the TCP connect and HELLO of ``connect()`` on ``s``, aborting when ``close()`` ran."""
        try:
            s.settimeout(self.cfg.connect_timeout_s)
            s.connect((self.cfg.host, self.cfg.port))
        except OSError as e:
            if self._close_epoch_moved(epoch):
                raise self._closed_during_connect(s) from e
            self.last_error = e
            self.state = SessionState.DISCONNECTED
            _close_socket(s)
            raise SessionIOError(
                f"Failed to connect to {self.cfg.host}:{self.cfg.port}: {e}"
            ) from e

        # After connect, switch to pump cadence timeout.
        s.settimeout(self.cfg.io_timeout_s)
        with self._lifecycle():
            still_open = self._close_epoch == epoch
            if still_open:
                self.sock = s
                self._deframe_state = DeframeState()
                self.state = SessionState.HELLO
        if not still_open:
            raise self._closed_during_connect(s)

        try:
            keys = perform_hello(
                sock=s,
                client_identity=self.client_identity,
                linkkey_hex=self.link_key_hex,
                timeout_s=self.cfg.hello_timeout_s,
            )
        except E27Error as e:
            if self._close_epoch_moved(epoch):
                raise self._closed_during_connect(s) from e
            self.last_error = e
            self._release_connecting_sock(s)
            # HELLO failure is a session setup failure; close and surface clearly.
            self._handle_disconnect(e)
            raise SessionProtocolError(
                f"HELLO failed for {self.cfg.host}:{self.cfg.port}: {e}"
            ) from e
        except OSError as e:
            if self._close_epoch_moved(epoch):
                raise self._closed_during_connect(s) from e
            self.last_error = e
            self._release_connecting_sock(s)
            self._handle_disconnect(e)
            raise SessionIOError(f"HELLO failed for {self.cfg.host}:{self.cfg.port}: {e}") from e
        finally:
            with contextlib.suppress(OSError):
                s.settimeout(self.cfg.io_timeout_s)

        info = SessionInfo(
            session_id=keys.session_id,
            session_key_hex=keys.session_key_hex,
            session_hmac_hex=keys.hmac_key_hex,
        )
        with self._lifecycle():
            still_open = self._close_epoch == epoch
            if still_open:
                self.info = info
                self.state = SessionState.ACTIVE
        if not still_open:
            raise self._closed_during_connect(s)
        self._tx_envelope_seq = 1
        self._reset_rx_envelope_seq()
        self._last_rx_at = time.monotonic()
        self._last_tx_at = self._last_rx_at
        self._last_exchange_at = self._last_rx_at

        logger.info("E27 HELLO complete; session_id=%s", info.session_id)

        if self.on_connected:
            self.on_connected(info)

        start_receiver = (
            self.cfg.auto_receive
            and self.on_message is not None
            and (self._loop_ref is not None or self.cfg.auto_receive_thread_fallback)
        )
        with self._lifecycle():
            still_open = self._close_epoch == epoch
            if still_open and start_receiver:
                self._start_receiver()
        if not still_open:
            raise self._closed_during_connect(s)

        return info

    def close(self) -> None:
        """
        Close the socket. Safe to call multiple times.

        A ``connect()`` in flight on another thread is aborted: its socket is
        shut down and closed at once, which ends a pending TCP connect or HELLO
        read, and that ``connect()`` raises ``SessionClosedError`` instead of
        making the session ACTIVE. The lifecycle lock is held only to take the
        connecting socket, so ``close()`` is safe on the event loop thread.
        Raises ``SessionError`` when the lifecycle lock cannot be acquired within
        the lifecycle lock timeout.
        """
        with self._lifecycle():
            self._close_epoch += 1
            connecting = self._connecting_sock
            self._connecting_sock = None
        if connecting is not None:
            with contextlib.suppress(OSError):
                connecting.shutdown(socket.SHUT_RDWR)
            _close_socket(connecting)
        self._closing = True
        try:
            in_recv_thread = (
                self._recv_thread is not None and threading.current_thread() is self._recv_thread
            )
            on_loop = self._running_loop_is_bound() and self._loop_ref is not None
            if self._loop_ref is not None:
                on_loop = on_loop and self._loop_ref.is_running()

            prev_join = self._recv_join_thread
            if prev_join is not None:
                if on_loop:
                    self._recv_join_thread = None
                else:
                    prev_join.join(timeout=2.0)
                    self._recv_join_thread = None

            self._set_recv_stop_flag()

            if self._outbound is not None:
                self._outbound.stop(fail_exc=SessionIOError("Session closed."))
                self._outbound = None
            if self.sock is not None:
                _close_socket(self.sock)
            self.sock = None
            self._deframe_state = None
            self._pending_frames = deque()
            self.info = None
            self.state = SessionState.DISCONNECTED

            recv_t = self._recv_thread
            if recv_t is not None and not in_recv_thread:
                if on_loop:
                    reap_target = recv_t

                    def _join_recv() -> None:
                        rt = reap_target
                        if rt is not None and rt is not threading.current_thread():
                            rt.join(timeout=1.0)
                        if self._recv_thread is rt:
                            self._recv_thread = None
                            self._recv_stop = None

                    jt = threading.Thread(target=_join_recv, name="e27-recv-join", daemon=True)
                    self._recv_join_thread = jt
                    jt.start()
                else:
                    self._join_recv_thread(recv_t)
                    self._recv_thread = None
                    self._recv_stop = None
            elif in_recv_thread:
                self._recv_stop = None
        finally:
            self._closing = False

    def handle_disconnect(self, err: Exception | None) -> None:
        self._handle_disconnect(err)

    # --------------------------
    # Transport helpers
    # --------------------------

    def _require_ready(self) -> None:
        if (
            self.state is not SessionState.ACTIVE
            or self.sock is None
            or self.info is None
            or self._deframe_state is None
        ):
            raise SessionNotReadyError(
                "Session is not ACTIVE/ready (call connect() successfully first)."
            )

    def _recv_some(self, *, max_bytes: int) -> bytes:
        """
        Read from socket; may raise TimeoutError or ConnectionError.
        Kept as a method so tests can monkeypatch it.
        """
        self._require_ready()
        assert self.sock is not None

        try:
            data = self.sock.recv(max_bytes)
        except TimeoutError as e:
            raise TimeoutError("Timed out waiting for data from the panel.") from e
        except OSError as e:
            raise SessionIOError(
                f"Socket read failed from {self.cfg.host}:{self.cfg.port}: {e}"
            ) from e

        if not data:
            raise SessionIOError(
                f"Connection closed by the panel ({self.cfg.host}:{self.cfg.port})."
            )

        return data

    def _raise_write_timeout(self, *, sent: int, total: int, write_timeout: float) -> None:
        raise SessionIOError(
            f"Socket write timed out to {self.cfg.host}:{self.cfg.port} "
            f"after {sent} of {total} bytes within {write_timeout}s."
        )

    def _wait_socket_writable(self, sock: socket.socket, *, deadline: float) -> None:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                _, writable, _ = select.select([], [sock], [], remaining)
            except (OSError, ValueError) as e:
                raise SessionIOError(
                    f"Socket write failed to {self.cfg.host}:{self.cfg.port}: {e}"
                ) from e
            if writable:
                return

    def _send_on_socket_with_deadline(
        self,
        sock: socket.socket,
        data: bytes,
        *,
        deadline: float,
        write_timeout: float,
    ) -> None:
        """Send without changing the socket blocking mode or timeout (recv shares the fd)."""
        total = len(data)
        sent = 0
        view = memoryview(data)
        send_flags = getattr(socket, "MSG_DONTWAIT", 0)
        while sent < total:
            if time.monotonic() >= deadline:
                self._raise_write_timeout(sent=sent, total=total, write_timeout=write_timeout)
            self._wait_socket_writable(sock, deadline=deadline)
            if time.monotonic() >= deadline:
                self._raise_write_timeout(sent=sent, total=total, write_timeout=write_timeout)
            try:
                if send_flags:
                    chunk = sock.send(view[sent:], send_flags)
                else:
                    chunk = sock.send(view[sent:])
            except BlockingIOError:
                continue
            except TimeoutError:
                continue
            except InterruptedError:
                continue
            if chunk == 0:
                raise SessionIOError(
                    f"Socket write stalled to {self.cfg.host}:{self.cfg.port} "
                    f"after {sent} of {total} bytes."
                )
            if chunk < total - sent and logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "Partial socket send to %s:%s: sent %d of %d bytes this "
                    "call (%d of %d total so far)",
                    self.cfg.host,
                    self.cfg.port,
                    chunk,
                    total - sent,
                    sent + chunk,
                    total,
                )
            sent += chunk

    def _send_on_transport_with_deadline(
        self,
        sock: Any,
        data: bytes,
        *,
        deadline: float,
        write_timeout: float,
    ) -> None:
        total = len(data)
        send_fn = getattr(sock, "send", None)
        if not callable(send_fn):
            if time.monotonic() >= deadline:
                self._raise_write_timeout(sent=0, total=total, write_timeout=write_timeout)
            sock.sendall(data)
            return
        sent = 0
        view = memoryview(data)
        while sent < total:
            if time.monotonic() >= deadline:
                self._raise_write_timeout(sent=sent, total=total, write_timeout=write_timeout)
            try:
                chunk = cast(int, send_fn(view[sent:]))
            except TimeoutError:
                continue
            if chunk == 0:
                raise SessionIOError(
                    f"Socket write stalled to {self.cfg.host}:{self.cfg.port} "
                    f"after {sent} of {total} bytes."
                )
            if chunk < total - sent and logger.isEnabledFor(logging.DEBUG):
                logger.debug(
                    "Partial socket send to %s:%s: sent %d of %d bytes this "
                    "call (%d of %d total so far)",
                    self.cfg.host,
                    self.cfg.port,
                    chunk,
                    total - sent,
                    sent + chunk,
                    total,
                )
            sent += chunk

    def _send_all(self, data: bytes) -> None:
        self._require_ready()
        assert self.sock is not None
        sock = self.sock
        write_timeout = float(self.cfg.io_write_timeout_s)
        deadline = time.monotonic() + write_timeout if write_timeout > 0 else float("inf")
        try:
            with self._send_lock:
                if isinstance(sock, socket.socket):
                    self._send_on_socket_with_deadline(
                        sock, data, deadline=deadline, write_timeout=write_timeout
                    )
                else:
                    self._send_on_transport_with_deadline(
                        sock, data, deadline=deadline, write_timeout=write_timeout
                    )
                now = time.monotonic()
                self._last_tx_at = now
                self._last_exchange_at = now
        except SessionIOError:
            raise
        except (OSError, ValueError) as e:
            raise SessionIOError(
                f"Socket write failed to {self.cfg.host}:{self.cfg.port}: {e}"
            ) from e

    # --------------------------
    # Framed receive pump
    # --------------------------

    def _recv_one_frame_no_crc(self, *, timeout_s: float) -> bytes:
        """
        Return the first valid frame_no_crc from the stream.

        frame_no_crc layout (per framing.deframe_feed):
            [protocol_byte][len_lo][len_hi][ciphertext...]
        """
        self._require_ready()
        assert self._deframe_state is not None
        if self._pending_frames:
            return self._pending_frames.popleft()

        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for a framed message from the panel.")

            try:
                chunk = self._recv_some(max_bytes=self.cfg.recv_max_bytes)
            except TimeoutError:
                # keep pumping until overall deadline; allow idle hooks for retries
                if self.on_idle:
                    with contextlib.suppress(Exception):
                        self._notify_idle()
                continue

            # Byte count only: the frame is not yet decoded, so we cannot tell whether
            # it is an authenticate or raw pass-through frame (decision 34).
            if self.cfg.wire_log and logger.isEnabledFor(logging.DEBUG):
                logger.debug("RX raw chunk (%d bytes)", len(chunk))

            results = deframe_feed(self._deframe_state, chunk)
            for r in results:
                if getattr(r, "ok", False):
                    if r.frame_no_crc is None:
                        continue
                    self._pending_frames.append(r.frame_no_crc)
                # CRC-bad or malformed frames: ignore and keep scanning.
                # If the framing layer provides details, emit at debug level.
                err = getattr(r, "error", None)
                if err:
                    logger.warning("Dropping invalid frame while resyncing: %s", err)
            if self._pending_frames:
                frame = self._pending_frames.popleft()
                return frame

    # --------------------------
    # Public send/recv API
    # --------------------------

    def wire_log_suppressed(self, obj: Mapping[str, Any]) -> bool:
        """Never hex-dump authenticate frames or raw pass-through frames."""
        if is_authenticate_message(obj):
            return True
        seq = obj.get("seq")
        return isinstance(seq, int) and seq in self.wire_log_suppress_seqs

    def send_json(
        self,
        obj: dict[str, Any],
        *,
        priority: OutboundPriority = OutboundPriority.NORMAL,
        on_sent: Callable[[float], None] | None = None,
        on_fail: Callable[[BaseException], None] | None = None,
    ) -> None:
        """
        Encrypt schema-0 payload (JSON UTF-8 bytes) and send as a framed message.
        """
        self._note_tx_json(obj)
        framed = self._encode_json(obj)
        if self._outbound is None:
            self._send_all(framed)
            if on_sent is not None:
                on_sent(time.monotonic())
            return

        item = OutboundItem(
            payload=framed,
            seq=obj.get("seq") if isinstance(obj.get("seq"), int) else None,
            kind="request",
            priority=priority,
            enqueued_at=time.monotonic(),
            on_sent=on_sent,
            on_fail=on_fail,
        )
        self._outbound.enqueue(item)

    def cancel_outbound_pending_seq(self, seq: int) -> bool:
        if self._outbound is None:
            return False
        return self._outbound.cancel_pending_seq(seq)

    def enable_outbound_queue(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        min_interval_s: float,
        max_burst: int,
    ) -> None:
        self._loop_ref = loop
        self._loop_thread_id = threading.get_ident()
        self._outbound = OutboundQueue(
            loop=loop,
            send_fn=self._send_all,
            min_interval_s=min_interval_s,
            max_burst=max_burst,
            logger=logger,
        )
        self._outbound.start()

    def _encode_json(self, obj: dict[str, Any]) -> bytes:
        self._require_ready()
        assert self.info is not None

        payload = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

        envelope_seq = self._tx_envelope_seq
        self._tx_envelope_seq = self._next_envelope_seq(envelope_seq)
        proto, ciphertext = encrypt_schema0_envelope(
            payload=payload,
            session_key=bytes.fromhex(self.info.session_key_hex),
            src=1,
            dest=0,
            head=0,
            envelope_seq=envelope_seq,
        )

        framed = frame_build(protocol_byte=proto, data_frame=ciphertext)
        if (
            self.cfg.wire_log
            and logger.isEnabledFor(logging.DEBUG)
            and not self.wire_log_suppressed(obj)
        ):
            logger.debug("TX framed (%d bytes)", len(framed))
        return framed

    def recv_json(self, *, timeout_s: float = 5.0) -> dict[str, Any]:
        """
        Receive one framed message, decrypt schema-0, parse JSON, return dict.
        """
        with self._recv_lock:
            self._require_ready()
            assert self.info is not None
            idle_check_at = time.monotonic() + timeout_s
            while True:
                if self.on_idle and time.monotonic() >= idle_check_at:
                    with contextlib.suppress(Exception):
                        self._notify_idle()
                    idle_check_at = time.monotonic() + timeout_s
                frame_no_crc = self._recv_one_frame_no_crc(timeout_s=timeout_s)
                if len(frame_no_crc) < 3:
                    logger.warning(
                        "Dropping short frame (len=%d) from %s:%s",
                        len(frame_no_crc),
                        self.cfg.host,
                        self.cfg.port,
                    )
                    raise SessionProtocolError(
                        f"Received an invalid frame (too short) from {self.cfg.host}:{self.cfg.port}."
                    )

                protocol_byte = frame_no_crc[0]
                frame_len = frame_no_crc[1] | (frame_no_crc[2] << 8)
                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug(
                        "RX frame header: protocol=0x%02x length=%d total=%d",
                        protocol_byte,
                        frame_len,
                        len(frame_no_crc),
                    )
                ciphertext = frame_no_crc[3:]  # skip protocol + 2-byte length

                try:
                    env = decrypt_schema0_envelope(
                        protocol_byte=protocol_byte,
                        ciphertext=ciphertext,
                        session_key=bytes.fromhex(self.info.session_key_hex),
                    )
                except Exception as e:
                    logger.warning(
                        "Dropping frame after decrypt failure: protocol=0x%02x length=%d ciphertext_len=%d error=%s",
                        protocol_byte,
                        frame_len,
                        len(ciphertext),
                        e,
                    )
                    raise SessionProtocolError(
                        f"Failed to decrypt schema-0 envelope from {self.cfg.host}:{self.cfg.port}: {e}"
                    ) from e
                self._note_rx_envelope_seq(env.envelope_seq)

                try:
                    obj = json.loads(env.payload.decode("utf-8"))
                except Exception as e:
                    logger.warning(
                        "Dropping frame after JSON decode failure: protocol=0x%02x length=%d error=%s",
                        protocol_byte,
                        frame_len,
                        e,
                    )
                    raise SessionProtocolError(
                        f"Received invalid JSON payload from {self.cfg.host}:{self.cfg.port}: {e}"
                    ) from e

                if not isinstance(obj, dict):
                    logger.warning(
                        "Dropping non-object JSON payload: protocol=0x%02x length=%d type=%s",
                        protocol_byte,
                        frame_len,
                        type(obj).__name__,
                    )
                    raise SessionProtocolError(
                        "Expected a JSON object (dict) but received "
                        f"{type(obj).__name__} from {self.cfg.host}:{self.cfg.port}."
                    )

                obj = cast(dict[str, Any], obj)
                if (
                    self.cfg.wire_log
                    and logger.isEnabledFor(logging.DEBUG)
                    and not self.wire_log_suppressed(obj)
                ):
                    logger.debug("RX frame_no_crc (%d bytes)", len(frame_no_crc))
                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug(
                        "RX json: session_id=%s seq=%s keys=%s",
                        obj.get("session_id"),
                        obj.get("seq"),
                        tuple(obj.keys()),
                    )
                    logger.debug(
                        "RX json decoded: domain=%s",
                        self._extract_domain_key(obj),
                    )
                self._note_rx_json(obj)
                self._rx_count += 1
                self._last_rx_at = time.monotonic()
                self._last_exchange_at = self._last_rx_at
                rx_hook = self.on_rx
                if rx_hook is not None:
                    rx_hook()
                return obj

    def pump_once(self, *, timeout_s: float = 0.5) -> dict[str, Any] | None:
        """
        One pump iteration: receive and dispatch exactly one message if available.

        Returns:
            The decoded JSON dict if one was received, else None on timeout.
        """
        try:
            obj = self.recv_json(timeout_s=timeout_s)
        except TimeoutError:
            if self.on_idle:
                self._notify_idle()
            return None
        except SessionNotReadyError:
            # Caller attempted to pump without a connected session.
            raise
        except (SessionIOError, SessionProtocolError) as e:
            # A transport/protocol failure means the session is no longer healthy.
            logger.warning(
                "Session pump failed (%s) in state=%s for %s:%s: %s",
                type(e).__name__,
                self.state.value,
                self.cfg.host,
                self.cfg.port,
                e,
            )
            self._handle_disconnect(e)
            raise
        except Exception as e:
            # Unexpected error: still treat as disconnect-worthy at the Session layer.
            logger.warning(
                "Unexpected session pump error (%s) in state=%s for %s:%s: %s",
                type(e).__name__,
                self.state.value,
                self.cfg.host,
                self.cfg.port,
                e,
            )
            self._handle_disconnect(e)
            raise

        if self.on_message:
            self._deliver_message(obj)

        return obj

    def _start_receiver(self) -> None:
        if self._recv_thread is not None:
            return
        if self._loop_ref is None and not self.cfg.auto_receive_thread_fallback:
            return
        self._recv_stop = threading.Event()
        self._recv_thread = threading.Thread(
            target=self._recv_loop,
            args=(self._recv_stop,),
            name="e27-recv",
            daemon=True,
        )
        self._recv_thread.start()

    def start_auto_receive(self) -> None:
        """Start auto-receive if enabled and a message handler is configured."""
        if (
            not self.cfg.auto_receive
            or self.on_message is None
            or self.state is not SessionState.ACTIVE
        ):
            return
        self._start_receiver()

    def _join_recv_thread(self, thread: threading.Thread) -> None:
        if thread is threading.current_thread():
            return
        thread.join(timeout=1.0)

    def _set_recv_stop_flag(self) -> None:
        if self._recv_stop is not None:
            self._recv_stop.set()

    def _stop_receiver(self) -> None:
        if self._recv_stop is not None:
            self._recv_stop.set()
        if self._recv_thread is None:
            self._recv_stop = None
            return
        if self._recv_thread is threading.current_thread():
            return
        self._join_recv_thread(self._recv_thread)
        self._recv_thread = None
        self._recv_stop = None

    def _is_disconnect_handled(self) -> bool:
        with self._disconnect_lock:
            return self._disconnect_handled

    def _try_begin_disconnect_teardown(self) -> bool:
        with self._disconnect_lock:
            if self._disconnect_handled:
                return False
            self._disconnect_handled = True
            return True

    def _recv_loop(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            if self._is_disconnect_handled():
                break
            if self.state is not SessionState.ACTIVE:
                stop_event.wait(0.1)
                continue
            try:
                obj = self.recv_json(timeout_s=self.cfg.io_timeout_s)
            except TimeoutError:
                if self.on_idle:
                    with contextlib.suppress(Exception):
                        self._notify_idle()
                continue
            except SessionNotReadyError:
                break
            except (SessionIOError, SessionProtocolError) as e:
                # stop_event: this receiver was stopped by a deliberate close (#8).
                # Its blocked recv fails once the socket closes; that is not a link
                # loss, and after close() resets _closing (or a reconnect resets
                # _disconnect_handled) it must not tear down the session again.
                if stop_event.is_set() or self._is_disconnect_handled() or self._closing:
                    break
                self._handle_disconnect(e)
                break
            except Exception as e:  # noqa: BLE001 -- preserve broad except handling intentionally
                if stop_event.is_set() or self._is_disconnect_handled() or self._closing:
                    break
                self._handle_disconnect(e)
                logger.warning("Session receive loop error: %s", e, exc_info=True)
                break

            if self.on_message:
                self._deliver_message(obj)

    def _handle_disconnect(self, err: Exception | None) -> None:
        if not self._try_begin_disconnect_teardown():
            return
        now = time.monotonic()
        rx_age = now - self._last_rx_at
        tx_age = now - self._last_tx_at
        exchange_age = now - self._last_exchange_at
        err_name = type(err).__name__ if err is not None else "None"
        err_msg = str(err) if err is not None else ""
        # A deliberate close is expected: debug. A real link loss: info, because
        # the client logs the single user-facing "Panel connection lost" warning.
        level = logging.DEBUG if getattr(self, "_closing", False) else logging.INFO
        logger.log(
            level,
            "Session disconnect: err=%s err_msg=%s state=%s host=%s port=%s rx_age=%.3fs "
            "tx_age=%.3fs exchange_age=%.3fs rx_count=%s last_rx_seq=%s last_rx_domain=%s "
            "last_tx_seq=%s last_tx_domain=%s",
            err_name,
            err_msg,
            self.state.value,
            self.cfg.host,
            self.cfg.port,
            rx_age,
            tx_age,
            exchange_age,
            self._rx_count,
            self._last_rx_json_seq,
            self._last_rx_json_domain,
            self._last_tx_json_seq,
            self._last_tx_json_domain,
        )
        self.last_error = err
        try:
            self.close()
        finally:
            if self.on_disconnected:
                self._notify_disconnected(err)

    @staticmethod
    def _extract_domain_key(obj: dict[str, Any]) -> str | None:
        for key in obj.keys():
            if key not in ("seq", "session_id"):
                return key
        return None

    def _note_rx_json(self, obj: dict[str, Any]) -> None:
        seq_val = obj.get("seq")
        if isinstance(seq_val, int):
            self._last_rx_json_seq = seq_val
        self._last_rx_json_keys = tuple(obj.keys())
        self._last_rx_json_domain = self._extract_domain_key(obj)

    def _note_tx_json(self, obj: dict[str, Any]) -> None:
        seq_val = obj.get("seq")
        if isinstance(seq_val, int):
            self._last_tx_json_seq = seq_val
        self._last_tx_json_keys = tuple(obj.keys())
        self._last_tx_json_domain = self._extract_domain_key(obj)

    def _reset_rx_envelope_seq(self) -> None:
        """Start inbound seq tracking afresh for a new HELLO/session."""
        self._last_rx_envelope_seq = None
        self._rx_seq_regressions = 0

    def _note_rx_envelope_seq(self, seq_val: int) -> None:
        """Track the inbound envelope seq; warn (never drop) when it does not increase.

        Warn-only for now: the frame is still processed. The WARNING is logged
        once per session; later repeats are counted at DEBUG. Only the two
        integers are logged.
        """
        last = self._last_rx_envelope_seq
        if last is not None and seq_val <= last:
            self._rx_seq_regressions += 1
            if self._rx_seq_regressions == 1:
                logger.warning(
                    "Inbound envelope seq did not increase (last=%d got=%d); frame kept",
                    last,
                    seq_val,
                )
            else:
                logger.debug(
                    "Inbound envelope seq did not increase (last=%d got=%d); count=%d",
                    last,
                    seq_val,
                    self._rx_seq_regressions,
                )
        self._last_rx_envelope_seq = seq_val

    def _next_envelope_seq(self, current: int) -> int:
        return self._wrap_seq(current + 1, wrap_to=1)

    @staticmethod
    def _wrap_seq(value: int, *, wrap_to: int) -> int:
        max_seq = 2_147_483_647
        if value > max_seq:
            return wrap_to
        if value <= 0:
            return wrap_to
        return value

    def reconnect(self) -> SessionInfo:
        """Mechanical reconnect helper (no backoff/policy).

        This is intentionally a convenience wrapper around close() + connect().
        Any retry/backoff strategy belongs above the Session layer.
        """
        self.close()
        return self.connect()
