"""
kernel.py — Internal kernel used by Elke27Client.

Goals:
- kernel.py stays stable as new message types are added.
- Features register:
    - inbound handlers (dispatcher routes)
    - outbound request builders (request registry)
- No outbound policy enforcement (by design for this phase).
  "No writes" is achieved simply by not registering write request builders.

Kernel responsibilities:
- Own Session, Dispatcher, PanelState, pending registry, event queue.
- Provide register_handler()/register_request()/request() APIs for features.
- Wire Session -> kernel -> Dispatcher.
- Stamp event headers and enqueue via emit(evt, ctx).

Notes
- This module intentionally keeps a small surface area.
- link() performs provisioning only; connect() requires explicit panel + client_identity.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import importlib
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import (
    Any,
    ParamSpec,
    cast,
)

LOG = logging.getLogger(__name__)

_CONNECT_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="e27-connect"
)
_P = ParamSpec("_P")

from . import discovery, link_deadline
from . import linking_thread as linking
from . import session_thread as session_mod
from .dispatcher_loop import (
    DispatchContext,
    Dispatcher,
    MessageKind,
    PagedBlock,
    PagedTransferKey,
    PendingRequest,
    RouteKey,
)
from .errors import (
    ConnectionLost,
    E27Error,
    E27HelloLinkRequired,
    E27HelloNoSession,
    E27HelloRejected,
    E27LinkTimeout,
    E27Timeout,
)
from .events import (
    UNSET_AT,
    UNSET_CLASSIFICATION,
    UNSET_ROUTE,
    UNSET_SEQ,
    UNSET_SESSION_ID,
    ApiError,
    AuthorizationRequiredEvent,
    ConnectionStateChanged,
    DispatchRoutingError,
    Event,
    stamp_event,
)
from .handlers.area import clear_all_area_exit_delay_pending
from .link_deadline import LinkDeadline, LinkProgress
from .outbound_loop import OutboundPriority
from .pending_loop import PendingResponseManager, consume_outcome
from .redact import redact_for_diagnostics
from .states import PanelState

RequestBuilder = Callable[..., Mapping[str, Any] | bool]  # returns payload dict or flag
SessionFactory = Callable[
    [session_mod.SessionConfig, linking.E27Identity, str], session_mod.Session
]


# Session setup failures where the panel refused HELLO; hello.py logs them at
# WARNING, so the client does not also report a lost connection (#61).
_HELLO_REFUSAL_ERRORS = (E27HelloNoSession, E27HelloRejected, E27HelloLinkRequired)
_SUPERSEDED = "Session connect was closed or superseded before it was installed."


def _close_session_quietly(s: session_mod.Session) -> None:
    """Close ``s``, which is being discarded, ignoring a lifecycle lock timeout.

    ``s`` was never installed, so it has no outbound queue and ``close()`` can only
    raise ``SessionError`` (the lifecycle lock timeout). Any other error is a bug
    and propagates.
    """
    with contextlib.suppress(session_mod.SessionError):
        s.close()


def _close_session_soon(s: session_mod.Session) -> None:
    """Start closing ``s`` on its own thread, off the event loop, without waiting."""
    threading.Thread(
        target=_close_session_quietly, args=(s,), name="e27-connect-abort", daemon=True
    ).start()


_DISPATCH_LISTENER_CALLBACK_FAILURES = (
    AttributeError,
    RuntimeError,
    TypeError,
    ValueError,
)


class RequestRegistry:
    """
    Maps a route key (domain,name) to a request payload builder callable.

    No policy enforcement here: if it's registered, it is allowed by definition.
    """

    def __init__(self) -> None:
        self._builders: dict[RouteKey, RequestBuilder] = {}

    def register(self, route: RouteKey, builder: RequestBuilder) -> None:
        self._builders[route] = builder

    def get(self, route: RouteKey) -> RequestBuilder | None:
        return self._builders.get(route)

    def require(self, route: RouteKey) -> RequestBuilder:
        b = self._builders.get(route)
        if b is None:
            raise KeyError(f"No request builder registered for route {route!r}")
        return b


class KernelError(RuntimeError):
    """Base exception for E27Kernel facade failures."""


class KernelNotLinkedError(KernelError):
    """Raised when connect() is called before link() established client identity/panel context."""


class KernelInvalidPanelError(KernelError):
    """Raised when a panel entry is missing required connection fields."""


class KernelMissingContextError(KernelError):
    """Raised when connect() is missing required panel/client_identity context."""


@dataclass(frozen=True, slots=True)
class _Subscriber:
    callback: Callable[[Event], None]
    kinds: set[str] | None = None


class _RequestState(StrEnum):
    IDLE = "idle"
    IN_FLIGHT = "in_flight"


@dataclass
class _QueuedRequest:
    seq: int
    domain: str
    name: str
    payload: Any
    pending: bool
    opaque: Any
    expected_route: RouteKey | None
    priority: OutboundPriority
    timeout_s: float
    attempt: int = 0
    deadline_at: float = 0.0
    """Monotonic time after which the queued request is failed unsent; 0.0 means no deadline."""


@dataclass(slots=True)
class KeepaliveStats:
    """Keepalive counters and timings since the kernel was created, plus whether a
    probe is outstanding right now.

    - ``probes_sent``: probes whose write to the panel was confirmed.
    - ``replies``: probes answered before their reply deadline.
    - ``rescued``: probes with no reply where other traffic arrived after the
      probe was written, so the link was kept. Always a subset of
      ``probe_timeouts``.
    - ``misses``: every failed keepalive check, including checks where the probe
      never left (send error, send-wait timeout, session not active), so it can
      exceed ``probes_sent - replies - rescued``.
    - ``consecutive_missed``: misses since the last good check.
    - ``last_round_trip_s`` / ``max_round_trip_s``: seconds from a probe's
      confirmed write to its reply, for the latest and the slowest reply.
    - ``probes_failed``: probes that never left (send error, send-wait timeout,
      abort).
    - ``probe_timeouts``: written probes whose reply deadline passed.
    - ``probe_in_flight``: a keepalive probe has started and not yet finished.

    A probe from a session that ``connect`` replaced is not counted after the
    replacement.
    """

    probes_sent: int = 0
    replies: int = 0
    rescued: int = 0
    misses: int = 0
    consecutive_missed: int = 0
    last_round_trip_s: float | None = None
    max_round_trip_s: float | None = None
    probes_failed: int = 0
    probe_timeouts: int = 0
    probe_in_flight: bool = False
    """True while a keepalive probe has started and not yet finished."""


@dataclass(slots=True)
class _KeepaliveProbe:
    """The outstanding keepalive probe: its seq and, once its write is confirmed,
    the send instant its round-trip time is measured from."""

    seq: int
    sent_at: float | None = None


def _queued_request_is_keepalive(item: _QueuedRequest) -> bool:
    if item.domain == "system" and item.name == "r_u_alive":
        return True
    return item.expected_route == ("system", "r_u_alive")


@dataclass(frozen=True, slots=True)
class KeepaliveTestHooks:
    """Optional hooks for offline keepalive/statechart tests (#79).

    Production code leaves this unset. Tests may inject a controllable sleep, a
    scheduler for keepalive reply timeouts, and a shorter probe send wait so
    probes run without wall-clock waits.
    """

    sleep: Callable[[float], Awaitable[None]] | None = None
    schedule_reply_timeout: Callable[[float, Callable[[], None]], None] | None = None
    send_wait_s: float | None = None
    """Seconds a probe may wait in the outbound queue before the transport is
    treated as wedged (#151). ``None`` keeps the production value of 30 s."""


def _queued_request_is_disarm(item: _QueuedRequest) -> bool:
    if item.domain != "area" or item.name != "set_arm_state":
        return False
    payload = _as_mapping(item.payload)
    return payload is not None and payload.get("arm_state") == "DISARMED"


def _queued_request_retry_after_send_allowed(item: _QueuedRequest) -> bool:
    """True when a confirmed send may be resent after a reply timeout (allowlist)."""
    if _queued_request_is_disarm(item):
        return True
    route = item.expected_route
    if route is None:
        return False
    _domain, name = route
    return name.startswith("get_")


class RawSeqTracker:
    """Raw pass-through seqs. In-flight seqs are never evicted; finished seqs
    stay for a bounded late-reply window (the last ``late_window`` finished)."""

    def __init__(self, late_window: int = 256) -> None:
        self._inflight: set[int] = set()
        self._recent: set[int] = set()
        self._recent_order: deque[int] = deque()
        self._late_window = late_window

    def mark(self, seq: int) -> None:
        self._inflight.add(seq)

    def finish(self, seq: int) -> None:
        if seq not in self._inflight:
            return
        self._inflight.discard(seq)
        if seq in self._recent:
            return
        self._recent.add(seq)
        self._recent_order.append(seq)
        while len(self._recent_order) > self._late_window:
            old = self._recent_order.popleft()
            if old not in self._inflight:
                self._recent.discard(old)

    def __contains__(self, seq: object) -> bool:
        return seq in self._inflight or seq in self._recent


@dataclass(frozen=True, slots=True)
class DiscoverResult:
    """Wrapper for discovery results to keep the public contract explicit."""

    panels: list[discovery.E27System]


# Default bound for the kernel's event deque (drop oldest when full).
DEFAULT_EVENT_QUEUE_MAXLEN = 4096


def _as_mapping(obj: object) -> Mapping[str, Any] | None:
    if isinstance(obj, Mapping):
        return cast(Mapping[str, Any], obj)
    return None


def _panel_host_port(panel: discovery.E27System | Mapping[str, Any]) -> tuple[str, int]:
    """
    Extract host/port from a discovery panel entry.

    Supports:
      - discovery.E27System (preferred)
      - dict-like panel entries with keys {panel_host/host/ip_address/ip} and {port}
    """
    if isinstance(panel, discovery.E27System):
        host = panel.panel_host
        port = int(panel.port)
        return host, port

    host = (
        panel.get("panel_host")
        or panel.get("host")
        or panel.get("ip_address")
        or panel.get("ip")
        or panel.get("address")
    )
    if not host or not isinstance(host, str):
        raise KernelInvalidPanelError(f"Discovered panel entry missing host/ip: {panel!r}")

    port = panel.get("port", 2101)
    if not isinstance(port, int) or port <= 0 or port > 65535:
        raise KernelInvalidPanelError(
            f"Discovered panel entry has invalid port={port!r}: {panel!r}"
        )

    return host, port


def _panel_display_name(panel: discovery.E27System | Mapping[str, Any] | None) -> str | None:
    """Extract an optional panel display name from panel context."""
    if panel is None:
        return None
    if isinstance(panel, discovery.E27System):
        return panel.panel_name or None

    name = panel.get("panel_name") or panel.get("name")
    if not isinstance(name, str):
        return None
    name = name.strip()
    return name or None


class E27Kernel:
    """
    High-level facade + kernel for E27.

    Lifecycle:
      1) panels = (await E27Kernel.discover()).panels
      2) link_keys = await elk.link(panels[0], client_identity, credentials)
      3) await elk.connect(
           link_keys, panel=panels[0], client_identity=client_identity
         )  # creates Session, HELLO, ACTIVE
      4) elk.request(...) and/or consume elk.drain_events()

    Dispatcher is synchronous and routes inbound messages to registered handlers.
    """

    _log: logging.Logger
    now: Callable[[], float]
    _session: session_mod.Session | None
    _owner: session_mod.Session | None
    _session_factory: SessionFactory | None
    _attempt: object | None
    _teardown_done: asyncio.Event | None
    state: PanelState
    dispatcher: Dispatcher
    requests: RequestRegistry
    _events: deque[Event]
    _seq: int
    _subscribers: dict[int, _Subscriber]
    _next_subscriber_id: int
    _request_timeout_s: float
    _request_max_retries: int
    _request_max_backoff_s: float
    _max_pending_requests: int
    _filter_attribs_to_configured: bool
    _outbound_min_interval_s: float
    _outbound_max_burst: int
    _last_link_keys: linking.E27LinkKeys | None
    _last_client_identity: linking.E27Identity | None
    _last_session_config: session_mod.SessionConfig | None
    _feature_modules: Sequence[str]
    _features_loaded: bool
    _features_lock: threading.Lock
    _next_transfer_id: int
    _disable_retries_for_routes: set[RouteKey]
    _pending_responses: PendingResponseManager
    _closing: bool
    _closed_explicitly: bool
    _sent_events: dict[int, asyncio.Event]
    _loop: asyncio.AbstractEventLoop | None
    _loop_thread_id: int | None
    _request_state: _RequestState
    _active_seq: int | None
    _active_timeout_handle: asyncio.TimerHandle | None
    _active_released: bool
    _active_request: _QueuedRequest | None
    _request_queue_high: deque[_QueuedRequest]
    _request_queue_normal: deque[_QueuedRequest]
    _keepalive_task: asyncio.Task[None] | None
    _keepalive_enabled: bool
    _keepalive_interval_s: float
    _keepalive_timeout_s: float
    _keepalive_max_missed: int
    _keepalive_missed: int
    _keepalive_stats: KeepaliveStats
    _rx_thread_at: float
    _keepalive_inflight: bool
    _keepalive_probe_requested: bool
    _keepalive_wake: asyncio.Event | None
    _keepalive_send_wait_s: float
    _active_sent_at: float | None

    DEFAULT_FEATURES: Sequence[str] = (
        "elke27_lib.features.control",
        "elke27_lib.features.log",
        "elke27_lib.features.system",
        "elke27_lib.features.area",
        "elke27_lib.features.barrier",
        "elke27_lib.features.bus_ios",
        "elke27_lib.features.light",
        "elke27_lib.features.lock",
        "elke27_lib.features.zone",
        "elke27_lib.features.output",
        "elke27_lib.features.tstat",
        "elke27_lib.features.network_param",
        "elke27_lib.features.rule",
        "elke27_lib.features.user",
        "elke27_lib.features.keypad",
    )

    def __init__(
        self,
        *,
        now_monotonic: Callable[[], float] = time.monotonic,
        # None means DEFAULT_EVENT_QUEUE_MAXLEN; an explicit 0 means unbounded.
        event_queue_maxlen: int | None = None,
        features: Sequence[str] | None = None,
        logger: logging.Logger | None = None,
        request_timeout_s: float = 5.0,
        request_max_retries: int = 2,
        request_max_backoff_s: float = 30.0,
        max_pending_requests: int = 64,
        outbound_min_interval_s: float = 0.05,
        outbound_max_burst: int = 1,
        filter_attribs_to_configured: bool = True,
        keepalive_test_hooks: KeepaliveTestHooks | None = None,
        skip_connect_bootstrap: bool = False,
        session_factory: SessionFactory | None = None,
    ) -> None:
        """``session_factory`` builds an in-process session in place of a TCP one.

        Its ``connect()`` runs on the event loop and must not block or start threads.
        """
        self._log = logger or logging.getLogger(__name__)
        self._session_factory = session_factory
        self.now = now_monotonic
        self._keepalive_test_hooks = keepalive_test_hooks

        # Kernel-owned components
        self._session = None
        self._owner = None
        self._attempt = None
        self._teardown_done = None
        self.state = PanelState()
        self.dispatcher = Dispatcher()
        self.requests = RequestRegistry()
        if event_queue_maxlen is None:
            event_queue_maxlen = DEFAULT_EVENT_QUEUE_MAXLEN
        self._events = deque(maxlen=(event_queue_maxlen or None))
        # Events dropped (oldest first) because the bounded event deque was full.
        self.events_dropped: int = 0
        self._events_dropped_warned = False
        self._seq = 1
        self._subscribers = {}
        self._dispatch_listeners: list[Callable[[int, tuple[str, str], bool], None]] = []
        self._next_subscriber_id = 1
        self._request_timeout_s = request_timeout_s
        self._request_max_retries = request_max_retries
        self._request_max_backoff_s = max(0.0, float(request_max_backoff_s))
        self._max_pending_requests = max(1, int(max_pending_requests))
        self._filter_attribs_to_configured = filter_attribs_to_configured
        self._skip_connect_bootstrap = skip_connect_bootstrap
        self._outbound_min_interval_s = outbound_min_interval_s
        self._outbound_max_burst = outbound_max_burst
        self._last_link_keys = None
        self._last_client_identity = None
        self._last_session_config = None
        self._feature_modules = features if features is not None else self.DEFAULT_FEATURES
        self._features_loaded = False
        self._features_lock = threading.Lock()
        self._next_transfer_id = 1
        self._disable_retries_for_routes = {
            # Barrier moves are sent at most once (no transport retry).
            ("barrier", "set_status"),
            ("area", "get_attribs"),
            ("zone", "get_attribs"),
            ("output", "get_attribs"),
            ("light", "get_attribs"),
            ("barrier", "get_attribs"),
            ("lock", "get_attribs"),
            ("tstat", "get_attribs"),
            ("user", "get_attribs"),
            ("keypad", "get_attribs"),
        }
        self._pending_responses = PendingResponseManager(now=self.now)
        # Seqs of raw pass-through requests: their contents are never logged.
        # In-flight seqs are kept until finished, then for the last 256 so late replies stay unlogged too.
        self._raw_passthrough_seqs: RawSeqTracker = RawSeqTracker()
        self._closing = False
        self._closed_explicitly = False
        self._sent_events = {}
        self._confirmed_sent_seqs: set[int] = set()
        self._keepalive_probe: _KeepaliveProbe | None = None
        # Correlation-only pending entries for fire-and-forget sends (#40). Nothing
        # waits on them, so they are dropped on close and on every connect.
        self._fire_and_forget_pending_seqs: set[int] = set()
        self._loop = None
        self._loop_thread_id = None
        self._request_state = _RequestState.IDLE
        self._active_seq = None
        self._active_sent_at = None
        self._active_timeout_handle = None
        self._active_released = False
        self._active_request = None
        self._request_queue_high = deque()
        self._request_queue_normal = deque()
        self._transport_retry_timers: set[asyncio.TimerHandle] = set()
        self._transport_retry_timer_by_seq: dict[int, asyncio.TimerHandle] = {}
        self._transport_retry_item_by_seq: dict[int, _QueuedRequest] = {}
        self._keepalive_task = None
        self._keepalive_enabled = False
        self._keepalive_interval_s = 30.0
        self._keepalive_timeout_s = 5.0
        self._keepalive_max_missed = 2
        hook_send_wait_s = keepalive_test_hooks.send_wait_s if keepalive_test_hooks else None
        self._keepalive_send_wait_s = 30.0 if hook_send_wait_s is None else hook_send_wait_s
        self._keepalive_stats = KeepaliveStats()
        self._keepalive_missed = 0
        now = self.now()
        self._rx_thread_at = now
        self._keepalive_inflight = False
        self._keepalive_probe_requested = False
        self._keepalive_wake = None

        # Always register dispatcher error envelope handler
        self.register_handler(("__error__", "__all__"), self._handle_dispatch_error_envelope)
        self.register_handler(("__error__", "panel_error"), self._handle_panel_error_envelope)

    @property
    def session(self) -> session_mod.Session:
        if self._session is None:
            raise KernelError("No active Session. Call connect() successfully first.")
        return self._session

    @property
    def ready(self) -> bool:
        return (
            self._session is not None
            and self._session.state is session_mod.SessionState.ACTIVE
            and self.state.panel.session_id is not None
            and bool(self.state.table_info_by_domain)
        )

    # -------------------------
    # Discovery / Provisioning / Connect facade
    # -------------------------

    @classmethod
    async def discover(
        cls,
        *,
        timeout: int = 10,  # noqa: ASYNC109 -- public keyword timeout stays stable
        address: str | None = None,
    ) -> DiscoverResult:
        """
        E27Kernel.discover uses the discovery.py module to find a list of discovered panels and
        returns the list with the data returned by discovery.AIOELKDiscovery.async_scan().
        """
        try:
            scanner = discovery.AIOELKDiscovery()
            panels_any = cast(
                object | None, await scanner.async_scan(timeout=timeout, address=address)
            )
        except Exception as e:
            LOG.warning("Discovery failed: %s", e, exc_info=True)
            raise KernelError(f"Discovery failed: {e}") from e

        if panels_any is None:
            panels_any = []
        if not isinstance(panels_any, list):
            raise KernelError(
                f"Discovery returned unexpected type {type(panels_any).__name__}; expected list."
            )

        out: list[discovery.E27System] = []
        panels_list = cast(list[object], panels_any)
        for i, p in enumerate(panels_list):
            if isinstance(p, discovery.E27System):
                out.append(p)
            else:
                raise KernelError(f"Discovery returned unexpected entry at index {i}: {p!r}")

        return DiscoverResult(panels=out)

    @staticmethod
    async def _await_tcp_api_link_in_thread(
        *,
        host: str,
        port: int,
        client_identity: linking.E27Identity,
        access_code: str,
        passphrase: str,
        deadline: LinkDeadline,
        cancel_event: threading.Event,
        progress: LinkProgress,
    ) -> linking.E27LinkKeys:
        outer_s = deadline.remaining_s() + link_deadline.LINK_WAIT_SLICE_S
        backstop = asyncio.timeout(outer_s)
        try:
            async with backstop:
                return await asyncio.to_thread(
                    linking.do_tcp_api_link,
                    host,
                    port,
                    client_identity=client_identity,
                    access_code=access_code,
                    passphrase=passphrase,
                    deadline=deadline,
                    cancel_event=cancel_event,
                    progress=progress,
                )
        except TimeoutError:
            if not backstop.expired():
                raise
            cancel_event.set()
            raise E27LinkTimeout(
                phase=progress.phase,
                total_timeout_s=deadline.total_timeout_s,
                api_link_sent=progress.api_link_sent,
            ) from None

    async def link(
        self,
        panel: discovery.E27System | dict[str, Any],
        client_identity: linking.E27Identity,
        credentials: Any,
        *,
        deadline: LinkDeadline,
    ) -> linking.E27LinkKeys:
        """
        E27Kernel.link accepts one element of the list returned by E27Kernel.discover plus
        linking.E27Identity (client_identity) and linking.E27Credentials (accesscode + passphrase)
        and returns E27LinkKeys.

        This is provisioning-time API_LINK; it is explicitly outside Session responsibility.
        """
        host, port = _panel_host_port(panel)

        if credentials is None:
            raise KernelError("link(): credentials are required.")

        # We expect credentials.access_code and credentials.passphrase (per requirement).
        access_code = getattr(credentials, "access_code", None) or getattr(
            credentials, "accesscode", None
        )
        passphrase = getattr(credentials, "passphrase", None)

        if not isinstance(access_code, str) or not access_code:
            raise KernelError("link(): credentials.access_code (string) is required.")
        if not isinstance(passphrase, str) or not passphrase:
            raise KernelError("link(): credentials.passphrase (string) is required.")

        deadline.raise_if_expired("connect")
        cancel_event = threading.Event()
        progress = LinkProgress()
        try:
            link_keys = await self._await_tcp_api_link_in_thread(
                host=host,
                port=port,
                client_identity=client_identity,
                access_code=access_code,
                passphrase=passphrase,
                deadline=deadline,
                cancel_event=cancel_event,
                progress=progress,
            )
        except asyncio.CancelledError:
            cancel_event.set()
            raise
        except E27LinkTimeout:
            raise
        except (E27Error, OSError, RuntimeError, ValueError) as e:
            raise KernelError(f"Linking failed for {host}:{port}: {e}") from e

        return link_keys

    async def connect(
        self,
        link_keys: linking.E27LinkKeys,
        *,
        panel: discovery.E27System | dict[str, Any] | None = None,
        client_identity: linking.E27Identity | None = None,
        session_config: session_mod.SessionConfig | None = None,
    ) -> session_mod.SessionState:
        """
        E27Kernel.connect accepts E27LinkKeys and client_identity, creates/stores a session.Session, performs HELLO,
        and returns the session state (confirming ACTIVE).

        Any prior session is torn down first, through the same teardown as
        ``close()``; when the new attempt then fails, the kernel stays closed. The
        new session owns the kernel from the start of its handshake, and only the
        owner's callbacks change kernel state. The attempt holds a claim from its
        first statement; ``close()`` or a newer ``connect()`` revokes it. The
        session is installed only when it is ACTIVE and the claim still stands;
        otherwise it is closed and ``KernelError`` is raised.
        """
        self._refuse_inside_keepalive_task("connect")
        attempt = object()
        self._attempt = attempt
        self._abort_connecting_session()
        await asyncio.to_thread(self.load_features_blocking, None)
        if self._attempt is not attempt:
            raise KernelError(_SUPERSEDED)
        self._loop = asyncio.get_running_loop()
        self._loop_thread_id = threading.get_ident()
        loop = self._loop
        if session_config is None and panel is None:
            raise KernelMissingContextError(
                "connect() requires panel context or session_config (HA must pass host/port)."
            )
        if client_identity is None:
            raise KernelMissingContextError(
                "connect() requires client_identity (Elke27Identity with mn/sn) for HELLO."
            )

        if session_config is None:
            if panel is None:
                raise KernelMissingContextError(
                    "connect() requires panel context or session_config (HA must pass host/port)."
                )  # pragma: no cover
            host, port = _panel_host_port(panel)
        else:
            host, port = session_config.host, session_config.port
        if (panel_name := _panel_display_name(panel)) is not None:
            self.state.panel.panel_name = panel_name

        missing_fields: list[str] = []
        for field in ("linkkey_hex", "linkhmac_hex"):
            if not getattr(link_keys, field, None):
                missing_fields.append(field)
        if missing_fields:
            raise KernelError(
                f"connect(): link_keys missing required fields: {', '.join(missing_fields)}"
            )

        link_key_hex = link_keys.linkkey_hex

        if not client_identity.mn or not client_identity.sn:
            raise KernelMissingContextError("connect() requires client_identity with mn and sn.")

        cfg = session_config or session_mod.SessionConfig(host=host, port=port)
        keepalive_settings = (
            bool(cfg.keepalive_enabled),
            float(cfg.keepalive_interval_s),
            float(cfg.keepalive_timeout_s),
            int(cfg.keepalive_max_missed),
        )
        cfg = replace(cfg, keepalive_enabled=False)

        self._owner = None
        await self._release_session("connect", announce_if_lost=False)
        if self._attempt is not attempt:
            raise KernelError(_SUPERSEDED)
        self._closed_explicitly = False
        if self._session_factory is None:
            s = session_mod.Session(
                cfg=cfg, client_identity=client_identity, link_key_hex=link_key_hex
            )
        else:
            s = self._session_factory(cfg, client_identity, link_key_hex)
        s.wire_log_suppress_seqs = self._raw_passthrough_seqs
        s.bind_loop(loop)

        self._owner = s
        s.on_message = self._while_owner(s, self._on_message)
        s.on_disconnected = self._while_owner(s, self._on_session_disconnected)
        s.on_idle = self._while_owner(s, self._on_idle)
        s.on_rx = self._while_owner(s, self._note_rx_on_receive_thread)

        def _do_connect_sync() -> session_mod.SessionInfo:
            return s.connect()

        connect_cf: concurrent.futures.Future[session_mod.SessionInfo]
        if self._session_factory is None:
            connect_cf = _CONNECT_EXECUTOR.submit(_do_connect_sync)
        else:
            connect_cf = concurrent.futures.Future()
            try:
                connect_cf.set_result(_do_connect_sync())
            except (E27Error, OSError, session_mod.SessionError) as exc:
                connect_cf.set_exception(exc)
            finally:
                if not connect_cf.done():
                    self._disown(s)
                    _close_session_soon(s)
        try:
            await asyncio.wrap_future(connect_cf, loop=loop)
        except asyncio.CancelledError:
            self._disown(s)
            _close_session_soon(s)

            def _close_after_connect(
                _cf: concurrent.futures.Future[session_mod.SessionInfo],
            ) -> None:
                try:
                    loop.call_soon_threadsafe(_close_session_quietly, s)
                except RuntimeError:
                    _close_session_quietly(s)

            connect_cf.add_done_callback(_close_after_connect)
            raise
        except Exception as e:
            self._disown(s)
            if self._attempt is not attempt and isinstance(e, session_mod.SessionClosedError):
                raise KernelError(_SUPERSEDED) from e
            raise KernelError(f"Session connect failed for {host}:{port}: {e}") from e

        if self._attempt is not attempt or s.state != session_mod.SessionState.ACTIVE:
            superseded = self._attempt is not attempt
            self._disown(s)
            await self._close_session(s)
            if superseded:
                raise KernelError(_SUPERSEDED)
            raise KernelError(
                f"Session connect completed but session.state is {s.state!r}, not ACTIVE."
            )

        self._session = s
        self._reset_outbound_send_tracking()
        self._drop_fire_and_forget_pending()
        (
            self._keepalive_enabled,
            self._keepalive_interval_s,
            self._keepalive_timeout_s,
            self._keepalive_max_missed,
        ) = keepalive_settings

        s.enable_outbound_queue(
            loop=self._loop,
            min_interval_s=self._outbound_min_interval_s,
            max_burst=self._outbound_max_burst,
        )

        self.state.panel.session_id = (
            s.info.session_id if s.info is not None else self.state.panel.session_id
        )
        # Mark connected before auto-receive so an immediate recv-thread disconnect
        # is handled as a link loss (#50), not a pre-connect setup failure (#80).
        self.state.panel.connected = True
        s.start_auto_receive()
        if not self.state.panel.connected:
            drop = ConnectionLost(
                "Session disconnected during connect() before the connection was established."
            )
            raise KernelError(f"Session connect failed for {host}:{port}: {drop}") from drop

        self.state.table_info_by_domain.clear()
        self.state.table_info_known.clear()
        self.state.bootstrap_counts_ready = False
        clear_all_area_exit_delay_pending(self.state)
        self._reset_inventory_state()
        for domain in ("area", "zone", "output", "light", "barrier", "lock", "tstat"):
            self.state.table_info_by_domain.setdefault(
                domain,
                {"table_elements": None, "increment_size": None},
            )
        self._emit_connection_state(connected=True)
        if not self._skip_connect_bootstrap:
            self._bootstrap_requests()
        self._last_link_keys = link_keys
        self._last_client_identity = client_identity
        self._last_session_config = cfg
        self._keepalive_missed = 0
        now = self.now()
        self._rx_thread_at = now
        if self._keepalive_enabled:
            self._start_keepalive()

        return s.state

    async def reconnect(self) -> session_mod.SessionState:
        """
        Reconnect using the most recent successful connect() parameters.
        """
        if (
            self._last_link_keys is None
            or self._last_client_identity is None
            or self._last_session_config is None
        ):
            raise KernelError("No prior connect() context available for reconnect().")
        await self.close()
        return await self.connect(
            self._last_link_keys,
            client_identity=self._last_client_identity,
            session_config=self._last_session_config,
        )

    async def close(self) -> None:
        """Close any active session. Idempotent.

        Revokes session ownership first, so neither the closed session nor a
        ``connect()`` still in flight can change kernel state afterwards; that
        ``connect()`` closes its session and raises instead of installing it.
        Stops the keepalive loop and waits for it, and any probe it was running,
        to finish before the session is closed. Raises ``KernelError`` when called
        from inside the keepalive task. The session of a ``connect()`` still in
        flight is closed at once, off the loop, which aborts its TCP connect or
        HELLO instead of letting it finish first.
        """
        self._attempt = None
        self._abort_connecting_session()
        self._owner = None
        await self._release_session("close", announce_if_lost=True)

    def _while_owner(
        self, s: session_mod.Session, callback: Callable[_P, None]
    ) -> Callable[_P, None]:
        """Wrap a callback of session ``s`` so it runs only while ``s`` owns the kernel."""

        def _gated(*args: _P.args, **kwargs: _P.kwargs) -> None:
            if s is self._owner:
                callback(*args, **kwargs)

        return _gated

    def _abort_connecting_session(self) -> None:
        """Revoke ownership and start closing, off the loop, the session of a
        ``connect()`` in flight.

        That session is the owner while it is not the installed session. Closing
        it aborts its ``Session.connect()`` right away, so a retired attempt never
        finishes HELLO or starts its receiver. The installed session is left alone.
        """
        s = self._owner
        if s is None or s is self._session:
            return
        self._owner = None
        _close_session_soon(s)

    def _disown(self, s: session_mod.Session) -> None:
        """Drop ownership when ``s`` still holds it."""
        if self._owner is s:
            self._owner = None

    async def _release_session(self, caller: str, *, announce_if_lost: bool) -> None:
        """Tear down the installed session: the one teardown ``close()`` and
        ``connect()`` share.

        Only one teardown runs at a time. A second ``close()`` or ``connect()``
        joins the one in flight and goes on once it has finished, so each
        teardown acts only on the session that was installed when it started.
        Stops keepalive and waits for it, zeroes the miss count, fails pending
        commands, closes the session and reports ``connected=False`` with reason
        ``closed``. When the session was already reported lost, that report is
        sent only if ``announce_if_lost`` is true, so a reconnect after a link
        drop does not report the drop twice. A cancellation that arrives while
        joining or while keepalive stops is held until the session is closed and
        then raised, so no revoked session is left installed.
        """
        if self._session is not None or self._teardown_done is not None:
            self._refuse_inside_keepalive_task(caller)
        cancelled: asyncio.CancelledError | None = None
        while (in_flight := self._teardown_done) is not None:
            try:
                await in_flight.wait()
            except asyncio.CancelledError as exc:
                cancelled = exc
        s = self._session
        if s is None:
            self._fail_all_pending_commands(KernelError("Kernel closed with no active session."))
            self._cancel_all_transport_retry_timers()
            if cancelled is not None:
                raise cancelled
            return
        done = asyncio.Event()
        self._teardown_done = done
        try:
            await self._tear_down(s, announce_if_lost=announce_if_lost)
        except asyncio.CancelledError as exc:
            cancelled = exc
        finally:
            self._teardown_done = None
            done.set()
        if cancelled is not None:
            raise cancelled

    async def _tear_down(self, s: session_mod.Session, *, announce_if_lost: bool) -> None:
        """Stop keepalive, fail pending commands, close ``s`` and report it closed.

        A cancellation that arrives while keepalive stops is held until ``s`` is
        closed and then raised.
        """
        cancelled: asyncio.CancelledError | None = None
        try:
            await self._stop_keepalive_and_wait()
        except asyncio.CancelledError as exc:
            cancelled = exc
        self._keepalive_missed = 0
        self._fail_all_pending_commands(KernelError("Kernel closed."))
        self._cancel_all_transport_retry_timers()

        self._session = None
        announce = announce_if_lost or self.state.panel.connected
        self._closing = True
        self._closed_explicitly = True
        self.state.panel.connected = False
        if self._log.isEnabledFor(logging.DEBUG):
            self._log.debug(
                "E27Kernel.close(): closing session (explicit) session_id=%s",
                s.info.session_id if s.info is not None else None,
            )
        try:
            await self._close_session(s)
        finally:
            self._closing = False
            if announce:
                self._emit_connection_state(connected=False, reason="closed")
        if cancelled is not None:
            raise cancelled

    async def _close_session(self, s: session_mod.Session) -> None:
        """Close ``s`` off the loop, logging a close that fails instead of raising."""
        try:
            await asyncio.to_thread(s.close)
        except (OSError, RuntimeError, session_mod.SessionError) as e:
            self._log.warning("E27Kernel.close(): session close failed: %s", e, exc_info=True)

    def _start_keepalive(self) -> None:
        if self._loop is None:
            return
        if self._keepalive_task is not None and not self._keepalive_task.done():
            return
        # Fresh event per keepalive run: an Event created under an earlier
        # (possibly closed) event loop must not be reused after reconnect.
        self._keepalive_wake = asyncio.Event()
        self._log.debug(
            "E27 keepalive armed (interval=%.1fs, timeout=%.1fs, max_missed=%d)",
            self._keepalive_interval_s,
            self._keepalive_timeout_s,
            self._keepalive_max_missed,
        )
        self._keepalive_task = self._loop.create_task(self._keepalive_loop())

    def _refuse_inside_keepalive_task(self, caller: str) -> None:
        """Raise ``KernelError`` when called from inside the keepalive task, which
        cannot stop and wait for itself."""
        task = self._keepalive_task
        if task is not None and task is asyncio.current_task():
            raise KernelError(f"{caller}() cannot run inside the keepalive task.")

    async def _stop_keepalive_and_wait(self) -> None:
        """Stop the keepalive loop and wait until its task, and any probe it was
        running, has finished.

        A probe releases its own transport and pending reply when it is cancelled,
        so once this returns nothing from the stopped loop is left in the request
        slot. A cancellation that arrives while waiting is held until the task
        has finished and is then raised, so a caller that restarts keepalive
        after a cancellation never runs two loops at once.
        """
        task = self._keepalive_task
        self._stop_keepalive()
        if task is None:
            return
        cancelled: asyncio.CancelledError | None = None
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError as exc:
                cancelled = exc
        consume_outcome(task)
        if cancelled is not None:
            raise cancelled

    def _stop_keepalive(self) -> None:
        if self._keepalive_task is None:
            self._keepalive_wake = None
            return
        if not self._keepalive_task.done():
            self._keepalive_task.cancel()
        self._keepalive_task = None
        self._keepalive_inflight = False
        self._keepalive_probe_requested = False
        self._keepalive_wake = None

    def request_link_check(self) -> None:
        """Probe the panel now instead of waiting for the next keepalive.

        Called when a request times out with no inbound traffic since it was
        sent, which usually means the link is dead. If the probe is not
        answered within ``keepalive_timeout_s`` the session is disconnected.
        """
        if not self._keepalive_enabled or self._session is None:
            return
        self._keepalive_probe_requested = True
        if self._keepalive_wake is not None:
            self._keepalive_wake.set()

    async def _keepalive_async_wait(self, delay: float) -> None:
        hooks = self._keepalive_test_hooks
        if hooks is not None and hooks.sleep is not None:
            await hooks.sleep(delay)
            return
        await asyncio.sleep(delay)

    async def _keepalive_sleep(self, delay: float) -> None:
        wake = self._keepalive_wake
        if wake is None or wake.is_set():
            if wake is not None:
                wake.clear()
            else:
                await self._keepalive_async_wait(delay)
            return
        hooks = self._keepalive_test_hooks
        sleep_fn = hooks.sleep if hooks is not None else None
        sleeper = asyncio.ensure_future(
            sleep_fn(delay) if sleep_fn is not None else asyncio.sleep(delay)
        )
        waker = asyncio.ensure_future(wake.wait())
        try:
            done, _ = await asyncio.wait({sleeper, waker}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleeper, waker):
                if not task.done():
                    task.cancel()
        wake.clear()
        if sleeper in done:
            sleeper.result()

    def _note_rx_on_receive_thread(self) -> None:
        """Stamp inbound liveness on the receive thread (#149).

        This stamp is the kernel's only liveness source: probe scheduling, the
        send-wait and reply rescues, and the silent-command check all read it.
        It runs before the message is marshalled onto the bound loop, so a busy
        or blocked loop cannot make traffic that already arrived look like
        silence.
        """
        self._rx_thread_at = self.now()

    @property
    def keepalive_stats(self) -> KeepaliveStats:
        """A copy of the keepalive counters; see ``KeepaliveStats``.

        ``rescued`` counts probes with no reply where other traffic arrived after
        the probe, so the link was kept.
        """
        return replace(
            self._keepalive_stats,
            consecutive_missed=self._keepalive_missed,
            probe_in_flight=self._keepalive_probe is not None,
        )

    async def _keepalive_loop(self) -> None:
        if self._keepalive_wake is None:
            self._keepalive_wake = asyncio.Event()
        while True:
            if self._closing:
                return
            if not self._keepalive_enabled:
                return
            # Schedule probes from the last *inbound* traffic. Outbound sends
            # (including unanswered commands and the probe itself) must not
            # postpone detection of a dead link.
            idle_for = self.now() - self._rx_thread_at
            wait_for = self._keepalive_interval_s - idle_for
            if wait_for > 0 and not self._keepalive_probe_requested:
                try:
                    await self._keepalive_sleep(wait_for)
                except asyncio.CancelledError:
                    return
                continue
            session = self._session
            if session is None or session.state is not session_mod.SessionState.ACTIVE:
                try:
                    await self._keepalive_async_wait(0.5)
                except asyncio.CancelledError:
                    return
                continue
            if not self._keepalive_probe_requested and (
                self._request_state is not _RequestState.IDLE
                or self._request_queue_high
                or self._request_queue_normal
            ):
                try:
                    await self._keepalive_async_wait(0.5)
                except asyncio.CancelledError:
                    return
                continue
            outbound = getattr(self._session, "_outbound", None)
            if (
                not self._keepalive_probe_requested
                and outbound is not None
                and not outbound.is_idle()
            ):
                try:
                    await self._keepalive_async_wait(0.5)
                except asyncio.CancelledError:
                    return
                continue
            if self._keepalive_inflight:
                try:
                    await self._keepalive_async_wait(0.5)
                except asyncio.CancelledError:
                    return
                continue
            forced = self._keepalive_probe_requested
            self._keepalive_probe_requested = False
            ok = await self._send_keepalive_request(force=forced)
            if ok:
                self._keepalive_missed = 0
                continue
            self._keepalive_missed += 1
            self._keepalive_stats.misses += 1
            self._log.debug(
                "E27 keepalive missed (missed=%d of %d)",
                self._keepalive_missed,
                self._keepalive_max_missed,
            )
            if self._keepalive_missed >= self._keepalive_max_missed:
                session.handle_disconnect(session_mod.SessionProtocolError("Keepalive timed out"))
                return
            self._keepalive_probe_requested = True

    def _abandon_unsent_probe(self, seq: int) -> None:
        """Forget a probe nobody will wait for, so a queued copy can never reach the panel later.

        Drops its pending reply and removes it from the request queue. If it already
        holds the in-flight slot and the transport has not started writing it, its
        transport is cancelled so the slot frees and the stale probe is not sent. A
        write the transport has already started cannot be recalled: the panel may
        still receive that probe, but nothing waits for its reply and it is not
        counted. Callers check ``was_request_sent`` first, so a probe confirmed
        written in the same loop pass as the send-wait timeout is counted as sent
        instead of abandoned.
        """
        self._pending_responses.drop(seq)
        self._remove_queued_seq(seq)
        self._sent_events.pop(seq, None)
        if (
            self._request_state is _RequestState.IN_FLIGHT
            and self._active_seq == seq
            and not self._active_released
            and self._active_sent_at is None
        ):
            self.cancel_command_transport(
                seq, E27Timeout(f"Keepalive probe abandoned: seq={seq}"), drop_pending_response=True
            )

    async def _send_keepalive_request(self, *, force: bool = False) -> bool:
        """Send one ``system.r_u_alive`` probe and report whether the link is alive.

        The reply deadline (``keepalive_timeout_s``) starts when the probe is
        written to the socket, so a probe still waiting in the outbound queue is
        not a miss (#151). One documented exception: if the probe has not been
        written to the socket within ``_keepalive_send_wait_s`` (30 s, or
        ``KeepaliveTestHooks.send_wait_s`` in tests, timed on the bound loop from
        when it was queued), the transport is treated as wedged and the check
        fails, unless inbound traffic arrived after the probe was queued. With
        the default ``keepalive_max_missed`` of 2 and the immediate follow-up
        probe, a wedged transport is disconnected about 60 s after the first
        probe is queued (two 30 s send waits back to back). The probe waiter is
        consumed on every exit, including a disconnect or send failure that
        fails it before send, so asyncio does not log an unretrieved exception.
        """
        self._set_loop_if_needed()
        if self._loop is None:
            return False
        if self._session is None or self._session.state is not session_mod.SessionState.ACTIVE:
            return False
        if not force and self.now() - self._rx_thread_at < self._keepalive_interval_s:
            return True
        if self._keepalive_inflight:
            return True
        if not force and (
            self._request_state is not _RequestState.IDLE
            or self._request_queue_high
            or self._request_queue_normal
        ):
            return True
        self._keepalive_inflight = True
        stats = self._keepalive_stats
        future: asyncio.Future[Mapping[str, Any]] | None = None
        seq = self._next_seq()
        probe = _KeepaliveProbe(seq)
        self._keepalive_probe = probe
        try:
            builder = self.requests.require(("system", "r_u_alive"))
            payload = builder()
            future = self._pending_responses.create(
                seq,
                command_key="system_r_u_alive",
                expected_route=("system", "r_u_alive"),
                loop=self._loop,
            )
            sent_event = asyncio.Event()
            self._register_sent_event(seq, sent_event)
            try:
                self._send_request_with_seq(
                    seq,
                    "system",
                    "r_u_alive",
                    payload,
                    pending=False,
                    opaque=None,
                    expected_route=("system", "r_u_alive"),
                    priority=OutboundPriority.HIGH,
                    timeout_s=self._keepalive_timeout_s,
                )
            except Exception:  # noqa: BLE001 -- preserve broad except handling intentionally
                self._abandon_unsent_probe(seq)
                stats.probes_failed += 1
                return False
            queued_at = self.now()
            try:
                # A HIGH-priority probe can wait behind one in-flight command
                # (up to its own reply timeout); never wait forever on a wedged
                # outbound queue.
                async with asyncio.timeout(self._keepalive_send_wait_s):
                    await sent_event.wait()
            except TimeoutError:
                if probe.sent_at is None:
                    self._abandon_unsent_probe(seq)
                    self._log.info(
                        "E27 keepalive probe could not be sent within %.1fs: seq=%s",
                        self._keepalive_send_wait_s,
                        seq,
                    )
                    stats.probes_failed += 1
                    return self._rx_thread_at > queued_at
                self._log.debug(
                    "E27 keepalive probe write confirmed as its %.1fs send wait ended: "
                    "seq=%s waited=%.3fs",
                    self._keepalive_send_wait_s,
                    seq,
                    self.now() - queued_at,
                )
            sent_at = probe.sent_at
            if sent_at is None:
                self._abandon_unsent_probe(seq)
                self._log.debug("E27 keepalive probe failed before it was sent: seq=%s", seq)
                stats.probes_failed += 1
                return False
            self.forget_request_sent(seq)
            stats.probes_sent += 1
            self._log.debug("E27 keepalive probe sent")
            try:
                await future
            except E27Timeout:
                stats.probe_timeouts += 1
                if self._log.isEnabledFor(logging.INFO):
                    self._log.info(
                        "E27 keepalive response missing for seq=%s session_id=%s",
                        seq,
                        self.state.panel.session_id,
                    )
                rescued = self._rx_thread_at > sent_at
                if rescued:
                    stats.rescued += 1
                    self._log.debug("E27 keepalive reply missing; later traffic kept the link")
                return rescued
            except Exception as exc:  # noqa: BLE001 -- keepalive probe must not crash the loop
                self._log.warning(
                    "E27 keepalive check failed: seq=%s session_id=%s error=%s",
                    seq,
                    self.state.panel.session_id,
                    exc,
                    exc_info=True,
                )
                return self._rx_thread_at > sent_at
            stats.replies += 1
            rtt = self.now() - sent_at
            stats.last_round_trip_s = rtt
            if stats.max_round_trip_s is None or rtt > stats.max_round_trip_s:
                stats.max_round_trip_s = rtt
            self._log.debug(
                "E27 keepalive round-trip ok in %.3fs (replies=%d, max=%.3fs, timeout=%.1fs)",
                rtt,
                stats.replies,
                stats.max_round_trip_s,
                self._keepalive_timeout_s,
            )
            return True
        except asyncio.CancelledError:
            self.cancel_command_transport(
                seq, ConnectionLost("Keepalive stopped while its probe was outstanding.")
            )
            raise
        finally:
            self._keepalive_probe = None
            self._keepalive_inflight = False
            if future is not None:
                consume_outcome(future)

    # -------------------------
    # Feature loading
    # -------------------------

    def load_features(self, modules: Sequence[str]) -> None:
        """Backward-compatible wrapper for blocking feature loading."""
        self.load_features_blocking(modules)

    def load_features_blocking(self, modules: Sequence[str] | None = None) -> None:
        """Import each module and invoke its register(elk) function (blocking)."""
        if not self._features_lock.acquire(timeout=30.0):
            raise KernelError("Feature load lock contention timed out.")
        try:
            if self._features_loaded:
                return
            for modname in modules or self._feature_modules:
                mod = importlib.import_module(modname)
                reg = getattr(mod, "register", None)
                if reg is None or not callable(reg):
                    raise RuntimeError(
                        f"Feature module {modname!r} has no callable register(elk) function"
                    )
                reg(self)
            self._features_loaded = True
        finally:
            self._features_lock.release()

    # -------------------------
    # Registration surface for features
    # -------------------------

    def register_handler(
        self, route: RouteKey, handler: Callable[[Mapping[str, Any], DispatchContext], bool]
    ) -> None:
        self.dispatcher.register(route, handler)

    def register_request(self, route: RouteKey, builder: RequestBuilder) -> None:
        self.requests.register(route, builder)

    def register_paged(
        self,
        route: RouteKey,
        *,
        merge_fn: Callable[[list[PagedBlock], int], Mapping[str, Any]],
        request_block: Callable[[int, PagedTransferKey], None] | None = None,
        timeout_s: float | None = None,
    ) -> None:
        self.dispatcher.register_paged(
            route,
            merge_fn=merge_fn,
            request_block=request_block,
            timeout_s=timeout_s,
        )

    def _reset_inventory_state(self) -> None:
        inv = self.state.inventory
        inv.configured_areas = set()
        inv.configured_zones = set()
        inv.configured_outputs = set()
        inv.configured_lights = set()
        inv.configured_barriers = set()
        inv.configured_locks = set()
        inv.configured_tstats = set()
        inv.configured_users = set()
        inv.configured_keypads = set()
        inv.configured_area_blocks_seen = set()
        inv.configured_zone_blocks_seen = set()
        inv.configured_area_blocks_requested = set()
        inv.configured_zone_blocks_requested = set()
        inv.configured_area_block_count = None
        inv.configured_zone_block_count = None
        inv.configured_area_blocks_remaining = None
        inv.configured_zone_blocks_remaining = None
        inv.configured_areas_complete = False
        inv.configured_zones_complete = False
        inv.configured_outputs_complete = False
        inv.configured_lights_complete = False
        inv.configured_barriers_complete = False
        inv.configured_locks_complete = False
        inv.configured_tstats_complete = False
        inv.configured_users_complete = False
        inv.configured_keypads_complete = False
        inv.area_names_logged = False
        inv.zone_names_logged = False
        inv.area_attribs_requested = set()
        inv.zone_attribs_requested = set()
        inv.output_attribs_requested = set()
        inv.light_attribs_requested = set()
        inv.barrier_attribs_requested = set()
        inv.lock_attribs_requested = set()
        inv.tstat_attribs_requested = set()
        inv.user_attribs_requested = set()
        inv.keypad_attribs_requested = set()
        inv.area_invalid_streak = 0
        inv.zone_invalid_streak = 0
        inv.area_last_invalid_id = None
        inv.zone_last_invalid_id = None
        inv.area_discovery_max_id = None
        inv.zone_discovery_max_id = None

    def _bootstrap_requests(self) -> None:
        if self._session is None:
            return

        for route in (
            ("area", "get_table_info"),
            ("zone", "get_table_info"),
            ("output", "get_table_info"),
            ("light", "get_table_info"),
            ("barrier", "get_table_info"),
            ("lock", "get_table_info"),
            ("tstat", "get_table_info"),
        ):
            if self.requests.get(route) is None:
                continue
            try:
                self.request(route)
            except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                continue

        for route in (
            ("area", "get_configured"),
            ("zone", "get_configured"),
            ("output", "get_configured"),
            ("light", "get_configured"),
            ("barrier", "get_configured"),
            ("lock", "get_configured"),
            ("tstat", "get_configured"),
            ("user", "get_configured"),
        ):
            if self.requests.get(route) is None:
                continue
            try:
                self.request(route, block_id=1)
            except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                continue

        zone_defs_route = ("zone", "get_defs")
        if self.requests.get(zone_defs_route) is not None:
            with contextlib.suppress(E27Error, KeyError, RuntimeError, TypeError, ValueError):
                self.request(zone_defs_route, block_id=1)

    def request_csm_refresh(
        self,
        *,
        auth_pin: int | None = None,
        domains: Sequence[str] | None = None,
    ) -> tuple[int, ...]:
        """
        Request minimal CSM refresh (authenticate + table_info only).

        Returns the sequence numbers of the table_info requests that were sent.
        """
        if self._session is None:
            raise KernelError("No active Session. Call connect() successfully first.")

        if auth_pin is not None and self.requests.get(("control", "authenticate")) is not None:
            with contextlib.suppress(E27Error, KeyError, RuntimeError, TypeError, ValueError):
                self.request(("control", "authenticate"), pin=auth_pin)

        sent: list[int] = []
        for domain in domains or ("area", "zone", "output", "light", "barrier", "lock", "tstat"):
            route = (domain, "get_table_info")
            if self.requests.get(route) is None:
                continue
            try:
                sent.append(self.request(route))
            except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                continue
        return tuple(sent)

    # -------------------------
    # Event subscriptions
    # -------------------------

    def subscribe(
        self, callback: Callable[[Event], None], *, kinds: Iterable[str] | None = None
    ) -> int:
        kind_set = set(kinds) if kinds is not None else None
        token = self._next_subscriber_id
        self._next_subscriber_id += 1
        self._subscribers[token] = _Subscriber(callback=callback, kinds=kind_set)
        return token

    def unsubscribe(self, token: int) -> bool:
        return self._subscribers.pop(token, None) is not None

    def add_dispatch_listener(
        self, listener: Callable[[int, tuple[str, str], bool], None]
    ) -> Callable[[], None]:
        self._dispatch_listeners.append(listener)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._dispatch_listeners.remove(listener)

        return remove

    def register_dispatch_correlation(
        self, seq: int, expected_route: tuple[str, str] | None
    ) -> None:
        self.dispatcher.add_pending(
            PendingRequest(
                seq=seq,
                expected_route=expected_route,
                created_at=self.now(),
                opaque=None,
            )
        )

    def drop_dispatch_correlation(self, seq: int) -> None:
        self.dispatcher.drop_pending(seq)

    # -------------------------
    # Session -> E27Kernel -> Dispatcher wiring
    # -------------------------

    def _on_message(self, msg: Mapping[str, Any]) -> None:
        """
        Hot path: keep this fast.

        - Update PanelState (session_id, last_message_at)
        - Dispatcher.dispatch(msg)
        - (Optional) handlers may emit events via elk.emit(...)
        """
        seq_val = msg.get("seq")
        if not isinstance(seq_val, int):
            auth_obj = _as_mapping(msg.get("authenticate"))
            if auth_obj is not None:
                auth_seq = auth_obj.get("seq")
                if isinstance(auth_seq, int) and auth_seq > 0:
                    seq_val = auth_seq
                    if "seq" not in msg:
                        msg = dict(msg)
                        msg["seq"] = auth_seq
                    if "session_id" not in msg:
                        auth_sid = auth_obj.get("session_id")
                        if isinstance(auth_sid, int):
                            if not isinstance(msg, dict):
                                msg = dict(msg)
                            msg["session_id"] = auth_sid
        awaited = False
        if isinstance(seq_val, int) and seq_val > 0:
            awaited = self._pending_responses.resolve(seq_val, msg)
            self._clear_pending_transport_retry_for_seq_threadsafe(seq_val)

        sid = msg.get("session_id")
        if isinstance(sid, int):
            self.state.panel.session_id = sid

        self.state.panel.last_message_at = self.now()

        if seq_val not in self._raw_passthrough_seqs and self._log.isEnabledFor(logging.DEBUG):
            # Redacted, and only built when DEBUG is on (no hot-path cost).
            self._log.debug("Inbound message: %s", redact_for_diagnostics(msg))

        # Raw pass-through replies (decision 34) go only to their pending future,
        # never to the feature handlers: handlers may log values and would fold
        # unvetted replies into library state.
        if seq_val in self._raw_passthrough_seqs:
            self._complete_raw_reply(msg)
            return

        result = self.dispatcher.dispatch(msg, awaited=awaited)
        if (
            isinstance(seq_val, int)
            and seq_val > 0
            and result.classification == "RESPONSE"
            and self._dispatch_listeners
        ):
            for listener in list(self._dispatch_listeners):
                try:
                    listener(seq_val, result.route, result.handled)
                except _DISPATCH_LISTENER_CALLBACK_FAILURES as dispatch_listener_failed:
                    self._log.warning(
                        "Dispatch listener failed: %s",
                        dispatch_listener_failed,
                        exc_info=True,
                    )
        if self._log.isEnabledFor(logging.DEBUG):
            self._log.debug(
                "Inbound routed: route=%s.%s seq=%s dispatched=%s",
                result.route[0],
                result.route[1],
                result.seq,
                result.handled,
            )
        seq_val = msg.get("seq")
        if isinstance(seq_val, int) and seq_val > 0:
            if self._request_state is _RequestState.IN_FLIGHT and seq_val == self._active_seq:
                self._cancel_active_timeout()
                self._complete_active(reason="reply")
            elif self._log.isEnabledFor(logging.DEBUG):
                self._log.debug(
                    "Late/unexpected reply: seq=%s active_seq=%s",
                    seq_val,
                    self._active_seq,
                )

    def _complete_raw_reply(self, msg: Mapping[str, Any]) -> None:
        seq_val = msg.get("seq")
        if not isinstance(seq_val, int) or seq_val <= 0:
            return
        self.dispatcher.drop_pending(seq_val)
        if self._request_state is _RequestState.IN_FLIGHT and seq_val == self._active_seq:
            self._cancel_active_timeout()
            self._complete_active(reason="reply")

    def _on_idle(self) -> None:
        self._try_send_next()

    def _on_session_disconnected(self, err: Exception | None) -> None:
        if self._closing:
            return
        if self._closed_explicitly and isinstance(err, session_mod.SessionIOError):
            return
        self._log.debug(
            "E27Kernel._on_session_disconnected: session reported disconnect err=%s",
            err,
        )
        was_connected = self.state.panel.connected
        self.state.panel.connected = False
        err_msg = (str(err) or None) if err is not None else None
        if not was_connected:
            # Session setup failed before connect() completed (#80 / O7b). Only a
            # panel HELLO refusal is surfaced as connected=False; other setup
            # failures must not look like a link drop with no prior connect.
            if isinstance(err, _HELLO_REFUSAL_ERRORS):
                self._emit_connection_state(
                    connected=False,
                    reason=None,
                    error_type=type(err).__name__ if err is not None else None,
                    hello_refused=True,
                    err_msg=err_msg,
                )
            return
        self.dispatcher.abort_paged_transfers()
        self._abort_requests(ConnectionLost("Session disconnected."))
        self._emit_connection_state(
            connected=False,
            reason=None,
            error_type=type(err).__name__ if err is not None else None,
            hello_refused=isinstance(err, _HELLO_REFUSAL_ERRORS),
            err_msg=err_msg,
        )

    def _is_valid_attrib_id(self, domain: str, entity_id: int) -> bool:
        if entity_id < 1:
            return False
        inv = self.state.inventory
        if (
            domain == "area"
            and inv.area_discovery_max_id is not None
            and entity_id > inv.area_discovery_max_id
        ):
            return False
        if (
            domain == "zone"
            and inv.zone_discovery_max_id is not None
            and entity_id > inv.zone_discovery_max_id
        ):
            return False
        if domain == "area" and inv.configured_areas and entity_id not in inv.configured_areas:
            return False
        if domain == "zone" and inv.configured_zones and entity_id not in inv.configured_zones:
            return False
        if (
            domain == "output"
            and inv.configured_outputs
            and entity_id not in inv.configured_outputs
        ):
            return False
        if domain == "light" and inv.configured_lights and entity_id not in inv.configured_lights:
            return False
        if (
            domain == "barrier"
            and inv.configured_barriers
            and entity_id not in inv.configured_barriers
        ):
            return False
        if domain == "lock" and inv.configured_locks and entity_id not in inv.configured_locks:
            return False
        if domain == "tstat" and inv.configured_tstats and entity_id not in inv.configured_tstats:
            return False
        if domain == "user" and inv.configured_users and entity_id not in inv.configured_users:
            return False
        if (
            domain == "keypad"
            and inv.configured_keypads
            and entity_id not in inv.configured_keypads
        ):
            return False
        table_info = self.state.table_info_by_domain.get(domain)
        if isinstance(table_info, Mapping):
            max_id = table_info.get("table_elements")
            if isinstance(max_id, int) and max_id >= 1 and entity_id > max_id:
                return False
        return True

    def _register_sent_event(self, seq: int, event: asyncio.Event) -> asyncio.Event:
        self._sent_events[seq] = event
        return event

    def _signal_sent_event(self, seq: int) -> None:
        event = self._sent_events.pop(seq, None)
        if event is None:
            return
        try:
            loop = getattr(event, "_loop", None)
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(event.set)
            else:
                event.set()
        except Exception as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
            self._log.warning("Event set failed: %s", exc, exc_info=True)
            event.set()

    def _set_loop_if_needed(self) -> None:
        if self._loop is not None:
            return
        try:
            self._loop = asyncio.get_running_loop()
            self._loop_thread_id = threading.get_ident()
        except RuntimeError:
            return

    def current_thread_runs_bound_loop(self) -> bool:
        return (
            self._loop is not None
            and self._loop_thread_id is not None
            and threading.get_ident() == self._loop_thread_id
        )

    def bind_loop_thread_for_tests(self, loop: asyncio.AbstractEventLoop) -> None:
        """Test-only: mark ``loop`` as the kernel's asyncio loop on this thread."""
        self._loop = loop
        self._loop_thread_id = threading.get_ident()

    def install_session_for_tests(self, session: session_mod.Session) -> None:
        """Test-only: install ``session`` as the kernel's session and its owner.

        This is the pair a successful ``connect()`` leaves, so the session's send
        failures and callbacks act on the kernel as the current link's do.
        """
        self._owner = session
        self._session = session

    def _enqueue_request(self, item: _QueuedRequest) -> None:
        if item.priority is OutboundPriority.HIGH:
            self._request_queue_high.append(item)
        else:
            self._request_queue_normal.append(item)
        self._kick_scheduler()

    def _kick_scheduler(self) -> None:
        self._set_loop_if_needed()
        if self._loop is None:
            self._try_send_next()
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is self._loop:
            self._try_send_next()
        elif self._loop.is_running():
            self._loop.call_soon_threadsafe(self._try_send_next)
        else:
            self._try_send_next()

    def _try_send_next(self) -> None:
        if self._request_state is not _RequestState.IDLE:
            return
        if not self._request_queue_high and not self._request_queue_normal:
            return
        if self._session is None:
            return
        session_state = getattr(self._session, "state", session_mod.SessionState.ACTIVE)
        if session_state is not session_mod.SessionState.ACTIVE:
            return

        item = (
            self._request_queue_high.popleft()
            if self._request_queue_high
            else self._request_queue_normal.popleft()
        )
        if self._is_past_deadline(item):
            self._expire_queued_command(item)
            self._kick_scheduler()
            return
        self._request_state = _RequestState.IN_FLIGHT
        self._active_seq = item.seq
        self._active_released = False
        self._active_request = item

        msg = self._build_request_message(item.seq, item.domain, item.name, item.payload)
        self._log_outbound(item.domain, item.name, msg)

        if item.pending:
            opaque = item.opaque
            if (
                opaque is None
                and item.expected_route is not None
                and self.dispatcher.is_paged(item.expected_route)
            ):
                payload_map = _as_mapping(item.payload)
                block_id = payload_map.get("block_id") if payload_map is not None else None
                if block_id in (None, 1):
                    opaque = PagedTransferKey(
                        session_id=self.state.panel.session_id,
                        transfer_id=self._next_transfer_id,
                        route=item.expected_route,
                    )
                    if self._log.isEnabledFor(logging.DEBUG):
                        self._log.debug(
                            "Paged transfer start: route=%s.%s seq=%s transfer_id=%s session_id=%s",
                            item.expected_route[0],
                            item.expected_route[1],
                            item.seq,
                            opaque.transfer_id,
                            opaque.session_id,
                        )
                    self._next_transfer_id += 1
                    item.opaque = opaque
            self.dispatcher.add_pending(
                PendingRequest(
                    seq=item.seq,
                    expected_route=item.expected_route,
                    created_at=self.now(),
                    opaque=item.opaque,
                )
            )

        s = self.session
        on_fail = self._send_failure_handler(s, item.seq)
        try:
            s.send_json(
                msg,
                priority=item.priority,
                on_sent=lambda _: self._on_request_sent(item.seq, item.timeout_s),
                on_fail=on_fail,
            )
        except Exception as exc:  # noqa: BLE001 -- on_fail settles this frame; the queue keeps draining
            on_fail(exc)

    def _on_request_sent(self, seq: int, timeout_s: float) -> None:
        """Record a write confirmation; only the active request may arm its reply deadline.

        A confirmation for any other seq (a replaced session's frame, a request
        already answered or failed, or this request's own write after its reply
        arrived first) must not cancel or replace the deadline of the request
        that is active now. It still records the write, so a caller waiting on
        the sent event, such as ``Elke27Client``, is released.
        """
        if self._active_seq != seq:
            self._mark_request_sent(seq)
            return
        self._active_sent_at = self.now()
        self._mark_request_sent(seq)
        self._arm_reply_timeout(seq, timeout_s)

    def _arm_reply_timeout(self, seq: int, timeout_s: float) -> None:
        if timeout_s <= 0:
            return
        self._set_loop_if_needed()
        if self._loop is None:
            return
        if self._active_timeout_handle is not None:
            self._active_timeout_handle.cancel()
        active = self._active_request
        hooks = self._keepalive_test_hooks
        schedule = (
            hooks.schedule_reply_timeout
            if hooks is not None
            and isinstance(active, _QueuedRequest)
            and _queued_request_is_keepalive(active)
            else None
        )
        if schedule is not None:
            schedule(timeout_s, lambda: self._on_reply_timeout(seq))
            return
        self._active_timeout_handle = self._loop.call_later(timeout_s, self._on_reply_timeout, seq)

    def _cancel_active_timeout(self) -> None:
        if self._active_timeout_handle is None:
            return
        self._active_timeout_handle.cancel()
        self._active_timeout_handle = None

    @staticmethod
    def transport_wait_budget_s(
        request_timeout_s: float,
        request_max_retries: int,
        request_max_backoff_s: float,
    ) -> float:
        """Worst-case wait for all transport attempts (timeouts + backoff between tries)."""
        attempts = max(1, int(request_max_retries) + 1)
        backoff_total = 0.0
        for attempt in range(1, int(request_max_retries) + 1):
            backoff_total += min(0.5 * (2 ** (attempt - 1)), float(request_max_backoff_s))
        return attempts * float(request_timeout_s) + backoff_total

    @property
    def request_timeout_s(self) -> float:
        """Default per-request timeout in seconds."""
        return self._request_timeout_s

    def command_transport_wait_budget_s(self, request_timeout_s: float) -> float:
        return self.transport_wait_budget_s(
            request_timeout_s,
            self._request_max_retries,
            self._request_max_backoff_s,
        )

    def _transport_backoff_s(self, attempt: int) -> float:
        """Backoff after attempt N (1-based); disarm retries skip this delay."""
        if attempt <= 0:
            return 0.0
        delay = 0.5 * (2 ** (attempt - 1))
        return min(delay, self._request_max_backoff_s)

    def _is_past_deadline(self, item: _QueuedRequest) -> bool:
        return item.deadline_at > 0.0 and self.now() >= item.deadline_at

    def _transport_retries_exhausted(self, item: _QueuedRequest) -> bool:
        return item.attempt >= self._request_max_retries

    def _transport_retry_allowed(self, item: _QueuedRequest, *, sent: bool) -> bool:
        if _queued_request_is_keepalive(item):
            return False
        if self._is_past_deadline(item):
            return False
        route = item.expected_route
        if route is not None and route in self._disable_retries_for_routes:
            return False
        if self._transport_retries_exhausted(item):
            return False
        if sent and not _queued_request_retry_after_send_allowed(item):
            return False
        # Raw pass-through frames are opaque: never resend automatically. A lost
        # reply surfaces as outcome-unknown and the caller re-reads (decision 34).
        if item.seq in self._raw_passthrough_seqs:
            return False
        return True

    def _drain_transport_retry_waiters(self) -> list[_QueuedRequest]:
        for handle in list(self._transport_retry_timers):
            handle.cancel()
        self._transport_retry_timers.clear()
        self._transport_retry_timer_by_seq.clear()
        waiting = list(self._transport_retry_item_by_seq.values())
        self._transport_retry_item_by_seq.clear()
        return waiting

    def _cancel_all_transport_retry_timers(self) -> None:
        self._drain_transport_retry_waiters()

    def _cancel_transport_retry_timer_for_seq(self, seq: int) -> None:
        handle = self._transport_retry_timer_by_seq.pop(seq, None)
        self._transport_retry_item_by_seq.pop(seq, None)
        if handle is None:
            return
        handle.cancel()
        self._transport_retry_timers.discard(handle)

    def _clear_pending_transport_retry_for_seq(self, seq: int) -> None:
        """Drop queued/backoff resends for seq after a reply arrives (including late)."""
        self._cancel_transport_retry_timer_for_seq(seq)
        self._remove_queued_seq(seq)

    def _clear_pending_transport_retry_for_seq_threadsafe(self, seq: int) -> None:
        """Marshal retry-state cleanup onto the event loop thread.

        _on_message runs on the transport recv thread; the retry timer maps and
        request deques are owned by the loop, so mutate them only there.
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            self._clear_pending_transport_retry_for_seq(seq)
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._clear_pending_transport_retry_for_seq(seq)
            return
        try:
            loop.call_soon_threadsafe(self._clear_pending_transport_retry_for_seq, seq)
        except RuntimeError:
            # Loop closed between the check and the call; nothing left to race.
            self._clear_pending_transport_retry_for_seq(seq)

    def _remove_queued_seq(self, seq: int) -> None:
        for queue in (self._request_queue_high, self._request_queue_normal):
            kept: deque[_QueuedRequest] = deque()
            while queue:
                item = queue.popleft()
                if item.seq == seq:
                    continue
                kept.append(item)
            queue.extend(kept)

    def cancel_command_transport(
        self, seq: int, exc: BaseException, *, drop_pending_response: bool = False
    ) -> None:
        """Stop transport retries for a command and fail its pending future."""
        self._cancel_transport_retry_timer_for_seq(seq)
        self._remove_queued_seq(seq)
        session = self._session
        if session is not None:
            cancel_outbound = getattr(session, "cancel_outbound_pending_seq", None)
            if cancel_outbound is not None:
                cancel_outbound(seq)

        def _finish_cancel() -> None:
            self.dispatcher.drop_pending(seq)
            if drop_pending_response:
                self._pending_responses.drop(seq)
            elif not self._pending_responses.fail(seq, exc):
                self._pending_responses.drop(seq)
            self._signal_sent_event(seq)

        if (
            self._request_state is _RequestState.IN_FLIGHT
            and self._active_seq == seq
            and not self._active_released
        ):
            _finish_cancel()
            self._complete_active(reason="cancelled")
            return
        _finish_cancel()

    def _fail_queued_command(self, item: _QueuedRequest, exc: BaseException) -> None:
        self._cancel_transport_retry_timer_for_seq(item.seq)
        self.dispatcher.drop_pending(item.seq)
        self._pending_responses.fail(item.seq, exc)
        self._signal_sent_event(item.seq)

    def _drop_fire_and_forget_pending(self) -> None:
        for seq in self._fire_and_forget_pending_seqs:
            self.dispatcher.drop_pending(seq)
        self._fire_and_forget_pending_seqs.clear()

    def _reset_outbound_send_tracking(self) -> None:
        self._confirmed_sent_seqs.clear()

    def _fail_all_pending_commands(self, exc: BaseException) -> None:
        self._reset_outbound_send_tracking()
        self._drop_fire_and_forget_pending()
        queued_items: list[_QueuedRequest] = self._drain_transport_retry_waiters()
        for queue in (self._request_queue_high, self._request_queue_normal):
            while queue:
                queued_items.append(queue.popleft())
        active_seq = self._active_seq
        if (
            self._request_state is _RequestState.IN_FLIGHT
            and active_seq is not None
            and not self._active_released
        ):
            self.dispatcher.drop_pending(active_seq)
            self._pending_responses.fail(active_seq, exc)
            self._signal_sent_event(active_seq)
            self._complete_active(reason="closed", kick=False)
        for item in queued_items:
            self._fail_queued_command(item, exc)
        self._pending_responses.fail_all(exc)
        self._signal_all_sent_events()

    def _signal_all_sent_events(self) -> None:
        seqs = list(self._sent_events.keys())
        for seq in seqs:
            self._signal_sent_event(seq)

    def _schedule_transport_requeue(self, item: _QueuedRequest) -> None:
        self._cancel_transport_retry_timer_for_seq(item.seq)
        if _queued_request_is_disarm(item):
            if item.priority is not OutboundPriority.HIGH:
                item = replace(item, priority=OutboundPriority.HIGH)
            self._request_queue_high.appendleft(item)
            self._kick_scheduler()
            return
        delay_s = self._transport_backoff_s(item.attempt)
        if delay_s <= 0.0:
            self._enqueue_request(item)
            return
        self._set_loop_if_needed()
        if self._loop is None:
            self._enqueue_request(item)
            return

        self._transport_retry_item_by_seq[item.seq] = item

        def _release() -> None:
            self._transport_retry_timers.discard(handle)
            self._transport_retry_timer_by_seq.pop(item.seq, None)
            self._transport_retry_item_by_seq.pop(item.seq, None)
            if self._is_past_deadline(item):
                self._expire_queued_command(item)
                return
            self._enqueue_request(item)

        handle = self._loop.call_later(delay_s, _release)
        self._transport_retry_timers.add(handle)
        self._transport_retry_timer_by_seq[item.seq] = handle

    def _handle_transport_failure(
        self,
        item: _QueuedRequest,
        exc: BaseException,
        *,
        sent: bool,
        was_active: bool,
        log_final_warning: bool,
    ) -> None:
        route = item.expected_route
        if self._transport_retry_allowed(item, sent=sent):
            if self._log.isEnabledFor(logging.DEBUG):
                if route is not None:
                    self._log.debug(
                        "E27 transport failure; retrying route=%s.%s seq=%s attempt=%s/%s error=%s",
                        route[0],
                        route[1],
                        item.seq,
                        item.attempt + 1,
                        self._request_max_retries,
                        exc,
                    )
                else:
                    self._log.debug(
                        "E27 transport failure; retrying seq=%s attempt=%s/%s error=%s",
                        item.seq,
                        item.attempt + 1,
                        self._request_max_retries,
                        exc,
                    )
            if not self._keeps_paged_correlation(item):
                self.dispatcher.drop_pending(item.seq)
            retry_item = replace(item, attempt=item.attempt + 1)
            if was_active and _queued_request_is_disarm(retry_item):
                self._cancel_transport_retry_timer_for_seq(retry_item.seq)
                if retry_item.priority is not OutboundPriority.HIGH:
                    retry_item = replace(retry_item, priority=OutboundPriority.HIGH)
                self._request_queue_high.appendleft(retry_item)
                self._complete_active(reason="transport_retry")
                return
            if was_active:
                self._complete_active(reason="transport_retry")
            self._schedule_transport_requeue(retry_item)
            return

        self.dispatcher.drop_pending(item.seq)
        self._pending_responses.fail(item.seq, exc)
        self._signal_sent_event(item.seq)
        if log_final_warning and self._log.isEnabledFor(logging.WARNING):
            if route is not None:
                self._log.warning(
                    "E27 transport failure (final): route=%s.%s seq=%s error=%s",
                    route[0],
                    route[1],
                    item.seq,
                    exc,
                )
            else:
                self._log.warning(
                    "E27 transport failure (final): seq=%s error=%s",
                    item.seq,
                    exc,
                )
        if was_active:
            self._complete_active(reason="transport_failed")
        self._fail_paged_request(item)

    def _keeps_paged_correlation(self, item: _QueuedRequest) -> bool:
        return (
            item.pending
            and item.expected_route is not None
            and self.dispatcher.is_paged(item.expected_route)
        )

    def _fail_paged_request(self, item: _QueuedRequest) -> None:
        if item.pending and isinstance(item.opaque, PagedTransferKey):
            self.dispatcher.fail_paged_request(item.opaque)

    def _expire_queued_command(self, item: _QueuedRequest) -> None:
        self._fail_queued_command(item, E27Timeout(f"Command deadline expired for seq={item.seq}"))
        self._fail_paged_request(item)

    def _on_reply_timeout(self, seq: int) -> None:
        if self._request_state is not _RequestState.IN_FLIGHT:
            return
        if self._active_released or self._active_seq != seq:
            return
        route = None
        if self._active_request is not None:
            route = self._active_request.expected_route
        sent_at = self._active_sent_at
        silent = sent_at is not None and self._rx_thread_at <= sent_at
        timeout_exc = E27Timeout(f"Response timed out for seq={seq}")
        active_item = self._active_request
        if active_item is not None and isinstance(active_item, _QueuedRequest):
            log_final = route != ("system", "r_u_alive")
            self._handle_transport_failure(
                active_item,
                timeout_exc,
                sent=sent_at is not None,
                was_active=True,
                log_final_warning=log_final,
            )
        else:
            if route is not None:
                self.dispatcher.drop_pending(seq)
            self._pending_responses.fail(seq, timeout_exc)
            if route == ("system", "r_u_alive"):
                self._log.debug("E27 keepalive reply timeout: seq=%s", seq)
            elif self._log.isEnabledFor(logging.WARNING):
                if route is not None:
                    self._log.warning(
                        "E27 reply timeout: route=%s.%s seq=%s",
                        route[0],
                        route[1],
                        seq,
                    )
                else:
                    self._log.warning("E27 reply timeout: seq=%s", seq)
            self._complete_active(reason="timeout")
        if silent and route != ("system", "r_u_alive"):
            # Nothing at all came back from the panel since this request was
            # sent: treat it as evidence of a dead link and probe right away.
            self.request_link_check()
        if route == ("system", "r_u_alive"):
            self._log.debug("E27 keepalive reply timeout: seq=%s", seq)

    def _send_failure_handler(
        self, s: session_mod.Session, seq: int
    ) -> Callable[[BaseException], None]:
        """Build the ``on_fail`` callback for frame ``seq`` written on session ``s``.

        The per-seq bookkeeping always runs, so the waiter and sent event of
        ``seq`` are released. Session effects (disconnect, completing the active
        request, transport retry) run only while ``s`` owns the kernel, and act
        on ``s``: a replaced session's late failure cannot take down the session
        installed after it.
        """

        def _on_fail(exc: BaseException) -> None:
            if s is self._owner:
                self._handle_send_failure(s, seq, exc)
                return
            self._mark_send_failed(seq, exc)

        return _on_fail

    def _handle_send_failure(self, s: session_mod.Session, seq: int, exc: BaseException) -> None:
        """Handle a failed write of ``seq`` on session ``s``, the session that wrote it."""
        if self._active_seq != seq:
            self._mark_send_failed(seq, exc)
            self._disconnect_session_on_io_error(s, exc)
            return
        if isinstance(exc, session_mod.SessionIOError):
            self.dispatcher.drop_pending(seq)
            self._pending_responses.fail(seq, exc)
            self._signal_sent_event(seq)
            if self._log.isEnabledFor(logging.WARNING):
                self._log.warning("E27 send failed: seq=%s error=%s", seq, exc)
            self._disconnect_session_on_io_error(s, exc)
            self._complete_active(reason="send_failed")
            return
        active_item = self._active_request
        if active_item is not None and isinstance(active_item, _QueuedRequest):
            self._handle_transport_failure(
                active_item,
                exc,
                sent=False,
                was_active=True,
                log_final_warning=True,
            )
            return
        self.dispatcher.drop_pending(seq)
        self._pending_responses.fail(seq, exc)
        self._signal_sent_event(seq)
        if self._log.isEnabledFor(logging.WARNING):
            self._log.warning("E27 send failed: seq=%s error=%s", seq, exc)
        self._complete_active(reason="send_failed")

    def _disconnect_session_on_io_error(self, s: session_mod.Session, exc: BaseException) -> None:
        if not isinstance(exc, session_mod.SessionIOError):
            return
        if s.state is not session_mod.SessionState.ACTIVE:
            return
        s.handle_disconnect(exc)

    def _complete_active(self, *, reason: str, kick: bool = True) -> None:
        _ = reason
        if self._active_released:
            return
        self._active_released = True
        self._cancel_active_timeout()
        self._active_seq = None
        self._active_sent_at = None
        self._active_request = None
        self._request_state = _RequestState.IDLE
        if kick:
            self._kick_scheduler()

    def _abort_requests(self, exc: BaseException) -> None:
        """Fail queued and in-flight commands on session loss (no transport retry)."""
        queued_items: list[_QueuedRequest] = self._drain_transport_retry_waiters()
        for queue in (self._request_queue_high, self._request_queue_normal):
            while queue:
                queued_items.append(queue.popleft())

        active_seq = self._active_seq
        if (
            self._request_state is _RequestState.IN_FLIGHT
            and active_seq is not None
            and not self._active_released
        ):
            self.dispatcher.drop_pending(active_seq)
            self._pending_responses.fail(active_seq, exc)
            self._signal_sent_event(active_seq)
            if self._log.isEnabledFor(logging.WARNING):
                self._log.warning("E27 in-flight request aborted: seq=%s error=%s", active_seq, exc)
            self._complete_active(reason="abort", kick=False)

        for item in queued_items:
            self.dispatcher.drop_pending(item.seq)
            self._pending_responses.fail(item.seq, exc)
            self._signal_sent_event(item.seq)

        self._pending_responses.fail_all(exc)

    def _mark_request_sent(self, seq: int) -> None:
        now = self.now()
        if seq in self._sent_events:
            self._confirmed_sent_seqs.add(seq)
        probe = self._keepalive_probe
        if probe is not None and probe.seq == seq:
            probe.sent_at = now
        self._signal_sent_event(seq)

    def was_request_sent(self, seq: int) -> bool:
        """True once the transport confirmed sending ``seq`` (on_sent fired)."""
        return seq in self._confirmed_sent_seqs

    def forget_request_sent(self, seq: int) -> None:
        self._confirmed_sent_seqs.discard(seq)

    def _mark_send_failed(self, seq: int, exc: BaseException) -> None:
        self.dispatcher.drop_pending(seq)
        self._pending_responses.fail(seq, exc)
        self._signal_sent_event(seq)

    # -------------------------
    # Outbound requests
    # -------------------------

    def request(
        self, route: RouteKey, /, *, pending: bool = True, opaque: Any = None, **kwargs: Any
    ) -> int:
        """
        Public outbound API: build payload via registry and send.

        pending=True:
          - Registers a PendingRequest with Dispatcher for seq-first correlation.
        """
        builder = self.requests.require(route)
        payload = builder(**kwargs)
        domain, name = route
        return self._send_request(
            domain, name, payload, pending=pending, opaque=opaque, expected_route=route
        )

    def _next_seq(self) -> int:
        max_seq = 2_147_483_647
        s = self._seq
        if s <= 0 or s > max_seq:
            s = 10
        next_val = s + 1
        if next_val > max_seq:
            next_val = 10
        self._seq = next_val
        return s

    def next_seq(self) -> int:
        return self._next_seq()

    @property
    def pending_responses(self) -> PendingResponseManager:
        return self._pending_responses

    def register_sent_event(self, seq: int, sent_event: asyncio.Event) -> None:
        self._register_sent_event(seq, sent_event)

    def send_request_with_seq(
        self,
        seq: int,
        domain: str,
        name: str,
        payload: Any,
        *,
        pending: bool,
        opaque: Any,
        expected_route: RouteKey | None,
        priority: OutboundPriority = OutboundPriority.NORMAL,
        timeout_s: float | None = None,
        expects_reply: bool = True,
    ) -> int:
        return self._send_request_with_seq(
            seq,
            domain,
            name,
            payload,
            pending=pending,
            opaque=opaque,
            expected_route=expected_route,
            priority=priority,
            timeout_s=timeout_s,
            expects_reply=expects_reply,
        )

    def _send_request(
        self,
        domain: str,
        name: str,
        payload: Any,
        *,
        pending: bool,
        opaque: Any,
        expected_route: RouteKey | None,
    ) -> int:
        """
        Mechanical request sender (no policy enforcement in this phase):
        - assigns seq
        - adds session_id if known
        - sends via Session.send_json()
        - optionally registers pending correlation by seq
        """
        seq = self._next_seq()
        return self._send_request_with_seq(
            seq,
            domain,
            name,
            payload,
            pending=pending,
            opaque=opaque,
            expected_route=expected_route,
        )

    def _send_request_with_seq(
        self,
        seq: int,
        domain: str,
        name: str,
        payload: Any,
        *,
        pending: bool,
        opaque: Any,
        expected_route: RouteKey | None,
        priority: OutboundPriority = OutboundPriority.NORMAL,
        timeout_s: float | None = None,
        expects_reply: bool = True,
    ) -> int:
        if self._session is None:
            raise KernelError("No active Session. Call connect() successfully first.")
        session_state = getattr(self._session, "state", session_mod.SessionState.ACTIVE)
        if session_state is not session_mod.SessionState.ACTIVE:
            raise KernelError(f"Session not active (state={session_state!r}).")
        self._set_loop_if_needed()
        if not expects_reply:
            msg = self._build_request_message(seq, domain, name, payload)
            self._log_outbound(domain, name, msg)
            if pending:
                self._fire_and_forget_pending_seqs.add(seq)
                # Register correlation only, so a reply is classified RESPONSE
                # rather than UNSOLICITED. Nothing waits on it.
                self.dispatcher.add_pending(
                    PendingRequest(
                        seq=seq,
                        expected_route=expected_route,
                        created_at=self.now(),
                        opaque=opaque,
                    )
                )
            s = self.session
            on_fail = self._send_failure_handler(s, seq)
            try:
                s.send_json(
                    msg,
                    priority=priority,
                    on_sent=lambda _: self._mark_request_sent(seq),
                    on_fail=on_fail,
                )
            except Exception as exc:
                if pending:
                    self.dispatcher.drop_pending(seq)
                    self._fire_and_forget_pending_seqs.discard(seq)
                on_fail(exc)
                raise KernelError(
                    f"Failed to send request {domain}.{name} seq={seq}: {exc}"
                ) from exc
            return seq

        timeout_value = (
            float(timeout_s) if timeout_s is not None else float(self._request_timeout_s)
        )
        effective_priority = priority
        if _queued_request_is_disarm(
            _QueuedRequest(
                seq=seq,
                domain=domain,
                name=name,
                payload=payload,
                pending=pending,
                opaque=opaque,
                expected_route=expected_route,
                priority=priority,
                timeout_s=timeout_value,
            )
        ):
            effective_priority = OutboundPriority.HIGH
        if domain == "system" and name == "r_u_alive":
            deadline_at = 0.0
        else:
            budget_s = self.command_transport_wait_budget_s(timeout_value)
            deadline_at = self.now() + budget_s
        queued = _QueuedRequest(
            seq=seq,
            domain=domain,
            name=name,
            payload=payload,
            pending=pending,
            opaque=opaque,
            expected_route=expected_route,
            priority=effective_priority,
            timeout_s=timeout_value,
            deadline_at=deadline_at,
        )
        self._enqueue_request(queued)
        return seq

    def _build_request_message(
        self, seq: int, domain: str, name: str, payload: Any
    ) -> dict[str, Any]:
        msg: dict[str, Any] = {"seq": seq}
        if self.state.panel.session_id is not None:
            msg["session_id"] = self.state.panel.session_id

        payload_map = _as_mapping(payload)
        if name == "__root__":
            msg[domain] = dict(payload_map) if payload_map is not None else payload
        elif payload_map is not None:
            msg[domain] = {name: dict(payload_map)}
        else:
            msg[domain] = {name: payload}
        return msg

    def mark_raw_passthrough(self, seq: int) -> None:
        """Suppress raw pass-through logging, dispatch and retries (decision 34).

        Inbound and outbound debug logs never include the message or reply body for
        marked seqs. In-flight seqs are never evicted; see ``finish_raw_passthrough``.
        """
        self._raw_passthrough_seqs.mark(seq)

    def finish_raw_passthrough(self, seq: int) -> None:
        """The caller is done waiting (reply, timeout or error). The seq stays
        suppressed in a bounded late-reply window."""
        self._raw_passthrough_seqs.finish(seq)

    def _log_outbound(self, domain: str, name: str, msg: Mapping[str, Any]) -> None:
        if domain == "control" and name == "r_u_alive":
            return
        if msg.get("seq") in self._raw_passthrough_seqs:
            return
        if not self._log.isEnabledFor(logging.DEBUG):
            return
        redacted = redact_for_diagnostics(msg)
        payload = json.dumps(redacted, sort_keys=True, separators=(",", ":"))
        if name in {"get_attribs", "get_configured"}:
            self._log.debug("Outbound request meta: route=%s.%s payload=%s", domain, name, payload)
        self._log.debug(
            "Outbound request seq=%s route=%s.%s session_id=%s msg=%s",
            msg.get("seq"),
            domain,
            name,
            msg.get("session_id"),
            payload,
        )

    # -------------------------
    # Event emission + queue
    # -------------------------

    def emit(self, evt: Event, ctx: DispatchContext) -> None:
        stamped = stamp_event(
            evt,
            at=self.now(),
            seq=ctx.seq,
            classification=ctx.classification,
            route=ctx.route,
            session_id=ctx.session_id
            if ctx.session_id is not None
            else self.state.panel.session_id,
        )
        self._log.debug("Emit event: %s", stamped)

        warn_drop = False
        maxlen = self._events.maxlen
        if maxlen is not None and len(self._events) >= maxlen:
            self.events_dropped += 1
            if not self._events_dropped_warned:
                self._events_dropped_warned = True
                warn_drop = True
        self._events.append(stamped)
        subscribers = list(self._subscribers.values())
        if warn_drop:
            # DEBUG, not WARNING: subscriber-only clients (e.g. Home Assistant) never
            # drain the deque, so it fills in normal use while subscribers miss nothing.
            self._log.debug(
                "Event queue full (maxlen=%d); dropping oldest events (counted in events_dropped)",
                self._events.maxlen,
            )

        for sub in subscribers:
            if sub.kinds is not None and stamped.kind not in sub.kinds:
                continue
            try:
                sub.callback(stamped)
            except (AttributeError, RuntimeError, TypeError, ValueError) as exc:
                self._log.warning("Event subscriber failed: %s", exc, exc_info=True)

    def drain_events(self) -> list[Event]:
        out: list[Event] = list(self._events)
        self._events.clear()
        return out

    def iter_events(self) -> Iterable[Event]:
        return iter(list(self._events))

    def _emit_connection_state(
        self,
        *,
        connected: bool,
        reason: str | None = None,
        error_type: str | None = None,
        hello_refused: bool = False,
        err_msg: str | None = None,
    ) -> None:
        ctx = DispatchContext(
            kind=MessageKind.UNKNOWN,
            seq=None,
            session_id=self.state.panel.session_id,
            route=("__local__", "connection_state"),
            classification="LOCAL",
            response_match=None,
            raw_route=None,
        )
        evt = ConnectionStateChanged(
            kind=ConnectionStateChanged.KIND,
            at=UNSET_AT,
            seq=UNSET_SEQ,
            classification=UNSET_CLASSIFICATION,
            route=UNSET_ROUTE,
            session_id=UNSET_SESSION_ID,
            connected=connected,
            reason=reason,
            error_type=error_type,
            hello_refused=hello_refused,
            err_msg=err_msg,
        )
        self.emit(evt, ctx=ctx)

    # -------------------------
    # Dispatcher error envelope handler
    # -------------------------

    def _handle_dispatch_error_envelope(self, msg: Mapping[str, Any], ctx: DispatchContext) -> bool:
        err_root = _as_mapping(msg.get("__error__"))
        if err_root is None or not err_root:
            return False

        code = next(iter(err_root))
        detail = _as_mapping(err_root.get(code))
        if detail is None:
            return False

        message = detail.get("message")
        keys = detail.get("keys")
        payload = detail.get("payload")
        severity = detail.get("severity")

        key_list: list[str] = []
        if isinstance(keys, list):
            keys_list = cast(list[object], keys)
            for item in keys_list:
                if isinstance(item, str):
                    key_list.append(item)
        if isinstance(payload, str):
            key_list.append(f"payload={payload}")

        evt = DispatchRoutingError(
            kind=DispatchRoutingError.KIND,
            at=UNSET_AT,
            seq=UNSET_SEQ,
            classification=UNSET_CLASSIFICATION,
            route=UNSET_ROUTE,
            session_id=UNSET_SESSION_ID,
            code=str(code),
            message=str(message) if isinstance(message, str) else "Dispatcher routing error",
            keys=tuple(key_list),
            severity=str(severity) if isinstance(severity, str) else "warning",
        )
        self.emit(evt, ctx=ctx)
        return True

    def _handle_panel_error_envelope(self, msg: Mapping[str, Any], ctx: DispatchContext) -> bool:
        error_code = msg.get("error_code")
        if isinstance(error_code, str):
            try:
                error_code = int(error_code)
            except ValueError:
                error_code = None
        if not isinstance(error_code, int):
            return False

        message = msg.get("error_message") or msg.get("error_text")
        if message is not None and not isinstance(message, str):
            message = None

        if error_code == 11008:
            evt = AuthorizationRequiredEvent(
                kind=AuthorizationRequiredEvent.KIND,
                at=UNSET_AT,
                seq=UNSET_SEQ,
                classification=UNSET_CLASSIFICATION,
                route=UNSET_ROUTE,
                session_id=UNSET_SESSION_ID,
                error_code=error_code,
                message=message,
            )
        else:
            evt = ApiError(
                kind=ApiError.KIND,
                at=UNSET_AT,
                seq=UNSET_SEQ,
                classification=UNSET_CLASSIFICATION,
                route=UNSET_ROUTE,
                session_id=UNSET_SESSION_ID,
                error_code=error_code,
                message=message,
            )
        self.emit(evt, ctx=ctx)
        return True
