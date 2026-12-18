"""
Stable client facade for Elke27.

This wraps the internal kernel/Session/Dispatcher with:
- structured results
- normalized typed errors
- readiness signaling
- event subscription helpers

See docs/CLIENT_CONTRACT.md for the stable client contract.
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextlib
import functools
import inspect
import json
import logging
import math
import threading
import time
import types
import types as types_mod
import typing
import warnings
from collections.abc import (
    AsyncIterator,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import asdict, dataclass
from dataclasses import field as dc_field
from dataclasses import replace as dc_replace
from datetime import UTC, datetime

_QueueEmpty = __import__("queue").Empty
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Literal,
    TypeAlias,
    TypeVar,
    cast,
    get_type_hints,
    overload,
)

if TYPE_CHECKING:
    from typing_extensions import override
else:

    def override(func):  # type: ignore[no-redef] -- typing_extensions only when TYPE_CHECKING
        return func


from . import discovery as discovery_mod
from . import linking_thread as linking_mod
from .area_delay import delay_state_from_area_status
from .arm_panel import arm_mode_from_panel_string as _arm_mode_from_panel_string
from .command_kinds import is_read_only_route
from .const import E27ErrorCode as PanelErrorCode
from .dispatcher_loop import PagedBlock, RouteKey
from .errors import (
    AuthorizationRequired,
    ConnectionLost,
    CryptoError,
    E27AuthFailed,
    E27Error,
    E27ErrorContext,
    E27HelloLinkRequired,
    E27HelloNoSession,
    E27HelloRejected,
    E27LinkInvalid,
    E27LinkSlotsFull,
    E27LinkTimeout,
    E27MissingContext,
    E27NotReady,
    E27PanelErrorResponse,
    E27ProtocolError,
    E27ProvisioningRequired,
    E27ProvisioningTimeout,
    E27Timeout,
    E27TransportError,
    Elke27AuthError,
    Elke27CommandOutcomeUnknownError,
    Elke27ConnectionError,
    Elke27CryptoError,
    Elke27DisconnectedError,
    Elke27Error,
    Elke27InvalidArgument,
    Elke27LinkRequiredError,
    Elke27LinkSlotsFullError,
    Elke27LinkTimeoutError,
    Elke27NightArmFirmwareTooOldError,
    Elke27PanelApplicationFirmwareUnknownError,
    Elke27PanelError,
    Elke27PermissionError,
    Elke27PinRequiredError,
    Elke27SnapshotPublicationError,
    Elke27StayInstantRequiredError,
    Elke27TimeoutError,
    InvalidCredentials,
    InvalidLinkKeys,
    InvalidPin,
    InvalidPinError,
    MissingContext,
    NotAuthenticatedError,
    PanelNotDisarmedError,
    PermissionDeniedError,
    ProtocolError,
    panel_error_from_code,
)
from .errors import (
    Elke27ProtocolError as Elke27ProtocolErrorV2,
)
from .events import (
    AreaAttribsUpdated,
    AreaConfiguredInventoryReady,
    AreaStatusUpdated,
    AreaTableInfoUpdated,
    AreaTroublesUpdated,
    BarrierConfiguredInventoryReady,
    BarrierStatusUpdated,
    BarrierTableInfoUpdated,
    ConnectionStateChanged,
    CsmSnapshotUpdated,
    Event,
    KeypadConfiguredInventoryReady,
    LightConfiguredInventoryReady,
    LightStatusUpdated,
    LightTableInfoUpdated,
    LockConfiguredInventoryReady,
    LockStatusUpdated,
    LockTableInfoUpdated,
    OutputConfiguredInventoryReady,
    OutputsStatusBulkUpdated,
    OutputStatusUpdated,
    OutputTableInfoUpdated,
    PanelAttribsUpdated,
    PanelVersionInfoUpdated,
    TstatConfiguredInventoryReady,
    TstatStatusUpdated,
    TstatTableInfoUpdated,
    UserConfiguredInventoryReady,
    ZoneAttribsUpdated,
    ZoneConfiguredInventoryReady,
    ZoneDefFlagsUpdated,
    ZoneDefsUpdated,
    ZonesStatusBulkUpdated,
    ZoneStatusUpdated,
    ZoneTableInfoUpdated,
)
from .firmware_version import (
    NIGHT_ARM_MIN_FIRMWARE,
    application_firmware_tuple_from_app_field,
    night_arm_supported_from_app_field,
    version_tuple_at_least,
)
from .generators.registry import COMMANDS, CommandSpec, MergeStrategy
from .handlers.area import (
    area_alarm_active,
    clear_all_area_exit_delay_pending,
    make_area_configured_merge,
)
from .handlers.zone import make_zone_configured_merge
from .kernel_loop import (
    DiscoverResult,
    E27Kernel,
    KernelError,
    KernelInvalidPanelError,
    KernelMissingContextError,
    KernelNotLinkedError,
    SessionFactory,
)
from .link_deadline import (
    DEFAULT_LINK_TOTAL_TIMEOUT_S,
    LinkDeadline,
    link_total_timeout_s_is_valid,
)
from .linking_thread import E27Identity, E27LinkKeys
from .loop_bridge_thread import LoopHopClosed, LoopHopTimeout, run_on_loop
from .outbound_loop import OutboundPriority
from .pending_loop import consume_outcome
from .permissions import (
    PermissionLevel,
    canonical_generator_key,
    permission_for_generator,
    requires_disarmed,
    requires_pin,
)
from .redact import redact_for_diagnostics
from .session_thread import (
    SessionConfig,
    SessionIOError,
    SessionNotReadyError,
    SessionProtocolError,
)
from .states import BarrierState as StateBarrierState
from .states import PanelState, update_csm_snapshot
from .tstat_units import decode_value as decode_tstat_value
from .types import (
    AreaState as V2AreaState,
)
from .types import (
    ArmMode,
    ClientConfig,
    CommandResult,
    CsmSnapshot,
    DiscoveredPanel,
    Elke27Event,
    EventType,
    LinkKeys,
    OutputDefinition,
    PanelInfo,
    PanelInventory,
    PanelSnapshot,
    TableInfo,
    ZoneDefinition,
    barrier_is_open,
)
from .types import (
    BarrierState as V2BarrierState,
)
from .types import (
    LightState as V2LightState,
)
from .types import (
    LockState as V2LockState,
)
from .types import (
    OutputState as V2OutputState,
)
from .types import (
    ThermostatState as V2ThermostatState,
)
from .types import (
    ZoneState as V2ZoneState,
)
from .util import is_ascii_digit_string, parse_pin_digits

T = TypeVar("T")
_LoopHopT = TypeVar("_LoopHopT", bound="Result[Any]")

# Upper bound on a paged reply's block_count; a larger value is a protocol error.
MAX_PAGED_BLOCK_COUNT = 256


@dataclass(frozen=True, slots=True)
class Result(Generic[T]):
    ok: bool
    data: T | None = None
    error: BaseException | None = None
    status_refresh_ok: bool | None = None

    @classmethod
    def success(cls: type[Result[T]], value: T) -> Result[T]:
        return cls(ok=True, data=value, error=None, status_refresh_ok=None)

    @classmethod
    def failure(cls: type[Result[T]], error: BaseException) -> Result[T]:
        return cls(ok=False, data=None, error=error, status_refresh_ok=None)

    def unwrap(self) -> T:
        if self.ok:
            if self.data is None:
                raise E27Error("Result missing expected data.")
            return self.data
        if self.error is not None:
            raise self.error
        raise E27Error("Unknown error.")


def _ok(value: T, *, status_refresh_ok: bool | None = None) -> Result[T]:
    return Result(ok=True, data=value, error=None, status_refresh_ok=status_refresh_ok)


def _err(error: BaseException) -> Result[T]:
    return Result(ok=False, data=None, error=error, status_refresh_ok=None)


__all__ = ["Elke27Client", "Result", "E27Identity", "E27LinkKeys"]


_CLIENT_EXCEPTIONS = (
    E27Error,
    KernelError,
    SessionNotReadyError,
    SessionIOError,
    SessionProtocolError,
    OSError,
    TimeoutError,
    ValueError,
    TypeError,
    KeyError,
    RuntimeError,
)


_BASE_SUPPORTED_ARM_MODES: frozenset[ArmMode] = frozenset({ArmMode.ARMED_AWAY, ArmMode.ARMED_STAY})
_PANEL_ARM_STATE_STAY_INST = "ARMED_STAY_INST"

_NON_ARM_STATES: frozenset[str] = frozenset({"ALARM_MEM"})


def _panel_arm_state_for_mode(mode: ArmMode) -> str:
    if mode is ArmMode.ARMED_NIGHT:
        return _PANEL_ARM_STATE_STAY_INST
    return mode.value.upper()


def _area_alarm_memory(alarm_mem: str | None, arm_state: str | None) -> bool | None:
    """True when the panel reports an unacknowledged alarm (``alarm_mem`` or ``ALARM_MEM``)."""
    if arm_state is not None and arm_state.strip().upper() in _NON_ARM_STATES:
        return True
    if alarm_mem is None:
        return None
    return alarm_mem.strip() != ""


_PANEL_ERROR_REASONS: dict[int, str] = {
    PanelErrorCode.ELKERR_UNRECOGNIZED_CMD: "command not recognized",
    # The panel answers a wrong user code on area.set_arm_state with 11004.
    PanelErrorCode.ELKERR_INVALID_PARAM: "invalid parameter (check the user code)",
    PanelErrorCode.ELKERR_INVALID_ID: "invalid ID",
    PanelErrorCode.ELKERR_TIMEOUT: "panel timed out",
    PanelErrorCode.ELKERR_NOAUTH: "not authorized",
    PanelErrorCode.ELKERR_NO_RESP: "no response from device",
    PanelErrorCode.ELKERR_NOT_READY: "area not ready (open or faulted zones)",
    PanelErrorCode.ELKERR_IN_USE: "in use",
    PanelErrorCode.ELKERR_INVALID_MODE: "invalid mode",
    PanelErrorCode.ELKERR_NOT_BYPASSABLE: "zone cannot be bypassed",
    PanelErrorCode.ELKERR_IN_ALARM: "area is in alarm; disarm to clear it first",
    PanelErrorCode.ELKERR_NOT_ALLOWED_WHEN_ARMED: "not allowed while armed",
    PanelErrorCode.ELKERR_INVALID_AREA: "invalid area",
    PanelErrorCode.ELKERR_NOT_ENABLE: "feature not enabled",
    PanelErrorCode.ELKERR_INVALID_SESSION: "invalid session",
    PanelErrorCode.ELKERR_INVALID_PIN: "invalid user code",
    PanelErrorCode.ELKERR_DURESS_USER_NOT_ALLOWED: "duress code not allowed",
    PanelErrorCode.ELKERR_ZWAVE_BUSY: "Z-Wave network busy",
}


def panel_error_reason(panel_error_code: int) -> str:
    """Return a short English reason for an E27 panel ``error_code``."""
    reason = _PANEL_ERROR_REASONS.get(panel_error_code)
    if reason is not None:
        return reason
    try:
        name = PanelErrorCode(panel_error_code).name
    except ValueError:
        return "unknown panel error"
    return name.removeprefix("ELKERR_").replace("_", " ").lower()


def _area_ready(ready: bool | None, ready_status: str | None) -> bool | None:
    """Return the area ready flag, deriving it from ``ready_status`` when needed.

    ``area.get_status`` reports ``ready_status`` (``RDY_AWAY``, ``RDY_STAY``,
    ``RDY_NOT``) rather than a ``ready`` boolean.
    """
    if ready is not None:
        return ready
    if not isinstance(ready_status, str):
        return None
    status = ready_status.strip().upper()
    if status == "RDY_NOT":
        return False
    if status.startswith("RDY_"):
        return True
    return None


def _annotation_type_names(annotation: object) -> set[str] | None:
    """Return the simple type names in a resolved or string annotation.

    Generators use ``from __future__ import annotations``, so annotations may be
    plain strings such as ``"int"`` or ``"int | str"``. Returns ``None`` when the
    annotation cannot be interpreted.
    """
    if annotation is inspect.Parameter.empty:
        return None
    if isinstance(annotation, str):
        names = {part.strip() for part in annotation.split("|")}
        return {name for name in names if name}
    if isinstance(annotation, type):
        return {annotation.__name__}
    origin = typing.get_origin(annotation)
    if origin is typing.Union or origin is types.UnionType:
        names: set[str] = set()
        for arg in typing.get_args(annotation):
            arg_names = _annotation_type_names(arg)
            if arg_names is None:
                return None
            names |= arg_names
        return names
    return None


def _generator_pin_wants_int(generator: Callable[..., Any], pin_param: inspect.Parameter) -> bool:
    """Return True when a generator's ``pin`` parameter accepts only ``int``.

    Resolves postponed (string) annotations with ``typing.get_type_hints`` and
    falls back to parsing the raw annotation text.
    """
    annotation: object = pin_param.annotation
    try:
        hints = get_type_hints(generator)
    except Exception:  # noqa: BLE001 -- unresolved names fall back to raw text
        hints = {}
    if "pin" in hints:
        annotation = hints["pin"]
    names = _annotation_type_names(annotation)
    if names is None:
        return False
    return "int" in names and "str" not in names


def _normalize_area_pin(pin: object, *, action: str) -> int:
    """Validate an arm/disarm PIN and return the integer sent on the wire.

    Accepts a digit string (leading zeros allowed, e.g. ``"0123"`` -> ``123``)
    or a positive ``int``. The panel's ``area.set_arm_state`` ``pin`` field is a
    JSON integer, so an all-zero PIN maps to ``0``, which is rejected.
    """
    if pin is None or pin == "":
        raise Elke27InvalidArgument(f"PIN is required to {action}.")
    pin_value = parse_pin_digits(pin)
    if pin_value is None:
        raise Elke27InvalidArgument("PIN must be a non-empty digit string.")
    if pin_value <= 0:
        raise Elke27InvalidArgument("PIN must be a positive number (all-zero PINs are invalid).")
    return pin_value


def _iter_causes(exc: BaseException) -> Iterable[BaseException]:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _resolve_link_total_timeout_s(
    *,
    total_timeout_s: float | None,
    timeout_s: float | None,
    stacklevel: int,
) -> float:
    if timeout_s is not None and total_timeout_s is not None:
        raise Elke27InvalidArgument("Pass only one of total_timeout_s or timeout_s when linking.")
    if timeout_s is not None:
        warnings.warn(
            "linking with timeout_s= applies that value separately to connect, "
            "discovery, and API_LINK; it is deprecated. Use total_timeout_s for one "
            "overall deadline. It will be removed in elke27 0.9.0 (#216).",
            DeprecationWarning,
            stacklevel=stacklevel,
        )
        budget = float(timeout_s)
    elif total_timeout_s is not None:
        budget = float(total_timeout_s)
    else:
        budget = DEFAULT_LINK_TOTAL_TIMEOUT_S
    if not link_total_timeout_s_is_valid(budget):
        raise Elke27InvalidArgument("total_timeout_s must be a finite number greater than zero.")
    return budget


def _link_required_from(err: BaseException) -> Elke27LinkRequiredError:
    code = getattr(err, "panel_error_code", None)
    msg = getattr(err, "panel_error_message", None)
    if isinstance(err, E27HelloLinkRequired):
        return Elke27LinkRequiredError(
            f"Panel rejected HELLO (error {code}: {msg or 'no message'}); linking required.",
            panel_error_code=code,
            panel_error_message=msg,
        )
    return Elke27LinkRequiredError("Linking required to perform this operation.")


class _FilteredMapping(Mapping[int, Any]):
    def __init__(self, source: Mapping[int, Any], allowed: Collection[int]) -> None:
        self._source: Mapping[int, Any] = source
        self._allowed: Collection[int] = allowed

    @override
    def __getitem__(self, key: int) -> Any:
        if key not in self._allowed:
            raise KeyError(key)
        return self._source[key]

    @override
    def __iter__(self) -> Iterator[int]:
        for key in self._source:
            if key in self._allowed:
                yield key

    @override
    def __len__(self) -> int:
        return sum(1 for key in self._source if key in self._allowed)


def _configured_ids_from_table(state: PanelState, domain: str) -> Collection[int]:
    info = state.table_info_by_domain.get(domain)
    if not isinstance(info, Mapping):
        return ()
    table_elements = info.get("table_elements")
    if not isinstance(table_elements, int) or table_elements < 1:
        return ()
    return range(1, table_elements + 1)


def _table_elements_for_domain(state: PanelState, domain: str) -> int | None:
    info = state.table_info_by_domain.get(domain)
    if not isinstance(info, Mapping):
        return None
    value = info.get("table_elements")
    if isinstance(value, int):
        return value
    return None


REPLY_PUBLICATION_COMMAND_KEYS: tuple[str, ...] = (
    "area_set_arm_state",
    "area_get_status",
    "zone_set_status",
    "zone_get_status",
    "zone_get_all_zones_status",
)

_MISSING_REPLY_PUBLICATION_COMMAND_KEYS = tuple(
    key for key in REPLY_PUBLICATION_COMMAND_KEYS if key not in COMMANDS
)
if _MISSING_REPLY_PUBLICATION_COMMAND_KEYS:
    raise RuntimeError(
        "Reply publication command keys missing from COMMANDS registry: "
        + ", ".join(sorted(_MISSING_REPLY_PUBLICATION_COMMAND_KEYS))
    )


class Elke27Client:
    """
    Stable client API for consumers (e.g., Home Assistant).

    This facade intentionally avoids HA-specific concepts.

    ``skip_connect_bootstrap`` is for unit/simulator tests only; Home Assistant
    integrations must never enable it. ``session_factory`` is for
    ``elke27_lib.testing.SimulatedPanel`` only; it is ignored when ``kernel`` is given.
    """

    def __init__(
        self,
        config: ClientConfig | None = None,
        *,
        kernel: E27Kernel | None = None,
        now_monotonic: Callable[[], float] | None = None,
        event_queue_maxlen: int | None = None,
        features: Sequence[str] | None = None,
        logger: logging.Logger | None = None,
        filter_attribs_to_configured: bool = True,
        enable_raw_passthrough: bool = False,
        skip_connect_bootstrap: bool = False,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self._log: logging.Logger = logger or logging.getLogger(__name__)
        # Raw API pass-through (decision 34) is off unless the caller opts in at
        # construction. The Home Assistant integration must never set this.
        self._raw_passthrough_enabled: bool = bool(enable_raw_passthrough)
        self._skip_connect_bootstrap: bool = skip_connect_bootstrap
        self._connection_lost_logged = False
        self._warned_arm_states: set[str] = set()
        self._connect_failures_warning_logged = False
        self._feature_modules: Sequence[str] | None = features
        self._v2_config: ClientConfig | None = config
        self._v2_client_identity: linking_mod.E27Identity | None = None
        self._connected: bool = False
        self._event_loop: asyncio.AbstractEventLoop | None = None
        queue_size = config.event_queue_size if config and config.event_queue_size > 0 else 256
        self._event_queue: asyncio.Queue[Elke27Event | None] = asyncio.Queue(maxsize=queue_size)
        self._event_seq_counter: int = 0
        self._event_session_id: int | None = None
        self._subscriber_callbacks: list[Callable[[Elke27Event], None]] = []
        self._typed_subscriber_callbacks: list[Callable[[Event], None]] = []
        self._subscriber_lock: threading.Lock = threading.Lock()
        self._subscriber_error_types: set[type] = set()
        self._kernel_event_token: int | None = None
        self._dispatch_listener_remove: Callable[[], None] | None = None
        self._now_monotonic: Callable[[], float] = now_monotonic or time.monotonic
        self._snapshot: PanelSnapshot = PanelSnapshot.empty()
        self._inventory_stamp: PanelInventory | None = None
        self._snapshot_version: int = 0
        self._stale_area_ids: set[int] = set()
        self._stale_zone_ids: set[int] = set()
        self._arm_write_inflight_area_ids: collections.Counter[int] = collections.Counter()
        self._reply_publication_by_seq: dict[int, asyncio.Future[None]] = {}
        # PIN of the last authenticate the panel accepted, and the session it was
        # accepted in. Cleared on disconnect, close, auth failure and session change.
        self._last_auth_pin: int | None = None
        self._auth_pin_session_id: int | None = None
        # Opt-in (off by default): re-send that PIN once after a reconnect.
        self._reauth_on_reconnect: bool = config.reauth_on_reconnect if config else False
        # True while the panel has accepted an authenticate in the current session.
        self._authenticated: bool = False
        self._last_auth_error_code: int | None = None
        self._reauth_tasks: set[asyncio.Task[None]] = set()
        # Bumped on disconnect/close; a re-auth started under an older epoch
        # must not restore the PIN or the authenticated flag.
        self._reauth_epoch: int = 0
        self._pending_bypass_by_area: dict[int, float] = {}
        self._last_disconnect_at: float | None = None
        self._reconnect_csm_snapshot: CsmSnapshot | None = None
        self._awaiting_reconnect_csm_check: bool = False
        if event_queue_maxlen is None:
            event_queue_maxlen = config.event_queue_maxlen if config is not None else None
        request_timeout_s = config.request_timeout_s if config is not None else 5.0
        if logger is None and config is not None and config.logger_name:
            self._log = logging.getLogger(config.logger_name)
        if kernel is None:
            outbound_min_interval_s = config.outbound_min_interval_s if config is not None else 0.05
            outbound_max_burst = config.outbound_max_burst if config is not None else 1
            self._kernel: E27Kernel = E27Kernel(
                now_monotonic=self._now_monotonic,
                event_queue_maxlen=event_queue_maxlen,
                features=features,
                logger=self._log,
                request_timeout_s=request_timeout_s,
                outbound_min_interval_s=outbound_min_interval_s,
                outbound_max_burst=outbound_max_burst,
                filter_attribs_to_configured=filter_attribs_to_configured,
                skip_connect_bootstrap=self._skip_connect_bootstrap,
                session_factory=session_factory,
            )
        else:
            self._kernel = kernel
        self._auth_role: str | None = None
        self._ready_event: asyncio.Event = asyncio.Event()
        self._inventory_ready: dict[str, bool] = {
            "area": False,
            "zone": False,
            "output": False,
        }
        self._status_pending: dict[str, set[int]] = {
            "area": set(),
            "zone": set(),
            "output": set(),
        }
        self._status_ready: dict[str, bool] = {
            "area": False,
            "zone": False,
            "output": False,
        }
        self._ensure_kernel_subscription()

    def bind_kernel_loop_thread_for_tests(self, loop: asyncio.AbstractEventLoop) -> None:
        """Test-only: record the kernel asyncio loop as bound to the current thread."""
        self._kernel.bind_loop_thread_for_tests(loop)

    def _detach_kernel_subscription(self) -> None:
        if self._dispatch_listener_remove is not None:
            self._dispatch_listener_remove()
            self._dispatch_listener_remove = None
        if self._kernel_event_token is not None:
            self._kernel.unsubscribe(self._kernel_event_token)
            self._kernel_event_token = None

    def _prepare_panel_connect_listeners(self) -> None:
        self._event_loop = asyncio.get_running_loop()
        self._ensure_kernel_subscription()

    def _ensure_kernel_subscription(self) -> None:
        if self._kernel_event_token is not None and self._dispatch_listener_remove is not None:
            return
        self._detach_kernel_subscription()
        self._kernel_event_token = self._kernel.subscribe(self._on_kernel_event)
        self._dispatch_listener_remove = self._kernel.add_dispatch_listener(
            self._on_kernel_dispatch_response
        )

    @property
    def state(self):
        return self._kernel.state

    @property
    def ready(self) -> bool:
        return self._kernel.ready and self._bootstrap_ready()

    @property
    def is_ready(self) -> bool:
        return self.ready

    def set_authenticated_role(self, role: str | None) -> None:
        """
        Set the current authenticated role ("any_user", "master", "installer") or None.
        """
        self._auth_role = role

    @property
    def bootstrap_complete_counts(self) -> bool:
        if self._kernel.state.bootstrap_counts_ready:
            return True
        table_info = self._kernel.state.table_info_by_domain
        for domain in ("area", "zone", "output", "tstat"):
            info = table_info.get(domain)
            if not isinstance(info, Mapping):
                return False
            if info.get("table_elements") is None:
                return False
        return False

    async def wait_ready(self, timeout_s: float) -> bool:
        if self.ready:
            return True
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=timeout_s)
        except TimeoutError:
            return False
        return True

    def subscribe(
        self,
        callback: Callable[[Elke27Event], None],
        *,
        kinds: Iterable[str] | None = None,
    ) -> Callable[[], bool]:
        del kinds
        if not self._subscriber_lock.acquire(timeout=30.0):
            raise RuntimeError("Subscriber lock contention timed out.")
        try:
            if callback in self._subscriber_callbacks:
                return lambda: self.unsubscribe(callback)
            self._subscriber_callbacks.append(callback)
        finally:
            self._subscriber_lock.release()
        return lambda: self.unsubscribe(callback)

    def unsubscribe(self, callback: Callable[[Elke27Event], None]) -> bool:
        if not self._subscriber_lock.acquire(timeout=30.0):
            return False
        try:
            if callback not in self._subscriber_callbacks:
                return False
            self._subscriber_callbacks.remove(callback)
            return True
        finally:
            self._subscriber_lock.release()

    def subscribe_typed(
        self,
        callback: Callable[[Event], None],
        *,
        kinds: Iterable[str] | None = None,
    ) -> Callable[[], bool]:
        del kinds
        if not self._subscriber_lock.acquire(timeout=30.0):
            raise RuntimeError("Subscriber lock contention timed out.")
        try:
            if callback in self._typed_subscriber_callbacks:
                return lambda: self.unsubscribe_typed(callback)
            self._typed_subscriber_callbacks.append(callback)
        finally:
            self._subscriber_lock.release()
        return lambda: self.unsubscribe_typed(callback)

    def unsubscribe_typed(self, callback: Callable[[Event], None]) -> bool:
        if not self._subscriber_lock.acquire(timeout=30.0):
            return False
        try:
            if callback not in self._typed_subscriber_callbacks:
                return False
            self._typed_subscriber_callbacks.remove(callback)
            return True
        finally:
            self._subscriber_lock.release()

    def drain_events(self) -> list[Event]:
        return self._kernel.drain_events()

    def iter_events(self) -> Iterable[Event]:
        return self._kernel.iter_events()

    # --- v2 public API (async-only, exceptions-only) ---
    @staticmethod
    def _default_identity() -> linking_mod.E27Identity:
        return linking_mod.E27Identity(
            mn="222", sn="000000001", fwver="0.1", hwver="0.1", osver="0.1"
        )

    def _coerce_identity(
        self, identity: object | linking_mod.E27Identity | None
    ) -> linking_mod.E27Identity:
        if identity is None:
            return self._default_identity()
        if isinstance(identity, linking_mod.E27Identity):
            return identity
        if not isinstance(identity, Mapping):
            raise Elke27InvalidArgument("client_identity must be a mapping with mn/sn fields.")
        identity_map = cast(Mapping[str, object], identity)
        mn = str(identity_map.get("mn") or "222")
        sn = str(identity_map.get("sn") or "00000001")
        fwver = str(identity_map.get("fwver") or "0.1")
        hwver = str(identity_map.get("hwver") or "0.1")
        osver = str(identity_map.get("osver") or "0.1")
        if not mn or not sn:
            raise Elke27InvalidArgument("client_identity requires non-empty mn and sn.")
        return linking_mod.E27Identity(mn=mn, sn=sn, fwver=fwver, hwver=hwver, osver=osver)

    def set_client_identity(
        self, client_identity: Mapping[str, str] | linking_mod.E27Identity
    ) -> None:
        """Set the protocol identity used for linking and future connections."""
        self._v2_client_identity = self._coerce_identity(client_identity)

    @staticmethod
    def _coerce_link_keys(link_keys: LinkKeys) -> linking_mod.E27LinkKeys:
        return linking_mod.E27LinkKeys(
            tempkey_hex=link_keys.tempkey_hex,
            linkkey_hex=link_keys.linkkey_hex,
            linkhmac_hex=link_keys.linkhmac_hex,
        )

    def _raise_v2_error(self, exc: BaseException, *, phase: str) -> None:
        del phase
        for err in _iter_causes(exc):
            if isinstance(err, E27LinkTimeout):
                raise Elke27LinkTimeoutError(
                    str(err),
                    phase=err.phase,
                    total_timeout_s=err.total_timeout_s,
                ) from None
        saw_kernel_wrapper = False
        for err in _iter_causes(exc):
            if isinstance(err, E27ProvisioningRequired):
                raise _link_required_from(err) from None
            if isinstance(err, (E27HelloRejected, E27HelloNoSession)):
                raise Elke27ProtocolErrorV2(str(err)) from None
            if isinstance(err, KernelMissingContextError):
                raise Elke27InvalidArgument("Missing required context for operation.") from None
            if isinstance(err, (KernelInvalidPanelError, KernelNotLinkedError)):
                raise Elke27ProtocolErrorV2("Protocol error.") from None
            if isinstance(err, KernelError):
                saw_kernel_wrapper = True
                continue
            if isinstance(
                err,
                (InvalidCredentials, E27AuthFailed, InvalidPinError, E27ProvisioningTimeout),
            ):
                raise Elke27AuthError("Authentication failed for provisioning.") from None
            if isinstance(err, (E27LinkInvalid, InvalidLinkKeys)):
                raise Elke27CryptoError("Link credentials appear invalid.") from None
            if isinstance(err, E27NotReady):
                raise Elke27ConnectionError("Panel not ready.") from None
            if isinstance(err, E27Timeout):
                raise Elke27TimeoutError("Operation timed out.") from None
            if isinstance(err, CryptoError):
                raise Elke27CryptoError("Cryptographic error.") from None
            if isinstance(err, E27LinkSlotsFull):
                raise Elke27LinkSlotsFullError(
                    panel_error_code=err.panel_error_code,
                    panel_error_message=err.panel_error_message,
                ) from None
            if isinstance(err, E27ProtocolError):
                raise Elke27ProtocolErrorV2("Protocol error.") from None
            if isinstance(err, (E27TransportError, OSError, ConnectionError)):
                raise Elke27ConnectionError("Connection error.") from None
            if isinstance(err, (TimeoutError, asyncio.TimeoutError)):
                raise Elke27TimeoutError("Operation timed out.") from None
            if isinstance(err, E27MissingContext):
                raise Elke27ProtocolErrorV2("Protocol error.") from None

        if saw_kernel_wrapper:
            raise Elke27ProtocolErrorV2("Protocol error.") from None

        raise Elke27ProtocolErrorV2("Operation failed.") from None

    def _is_transient_connect_error(self, exc: BaseException) -> bool:
        for err in _iter_causes(exc):
            if isinstance(
                err,
                (
                    E27ProvisioningRequired,
                    KernelMissingContextError,
                    E27ProvisioningTimeout,
                    InvalidCredentials,
                    E27AuthFailed,
                    InvalidPinError,
                    E27LinkInvalid,
                    InvalidLinkKeys,
                    CryptoError,
                    E27ProtocolError,
                    E27MissingContext,
                    KernelInvalidPanelError,
                    KernelNotLinkedError,
                ),
            ):
                return False
            if isinstance(
                err,
                (
                    E27TransportError,
                    OSError,
                    ConnectionError,
                    TimeoutError,
                    asyncio.TimeoutError,
                    E27Timeout,
                    E27NotReady,
                ),
            ):
                return True
        return False

    def _is_retryable_connect_error(self, exc: BaseException) -> bool:
        return self._is_transient_connect_error(exc)

    def _log_connect_attempt_failure(
        self, attempt: int, exc: BaseException, *, will_retry: bool = False
    ) -> None:
        message = "Connect failed (attempt %s/2): %s"
        if will_retry:
            if self._log.isEnabledFor(logging.DEBUG):
                self._log.debug(message, attempt, exc)
            return
        if not self._is_transient_connect_error(exc):
            if any(
                isinstance(e, (E27HelloLinkRequired, E27HelloRejected, E27HelloNoSession))
                for e in _iter_causes(exc)
            ):
                # Expected panel rejection, already logged at WARNING by hello.py.
                self._log.debug(message, attempt, exc)
                return
            self._log.error(message, attempt, exc, exc_info=True)
            return
        if self._connection_lost_logged:
            if self._log.isEnabledFor(logging.DEBUG):
                self._log.debug(message, attempt, exc)
            return
        if not self._connect_failures_warning_logged:
            self._log.warning(message, attempt, exc)
            self._connect_failures_warning_logged = True
            return
        if self._log.isEnabledFor(logging.DEBUG):
            self._log.debug(message, attempt, exc)

    def _panel_error_for_async_execute(
        self,
        command_key: str,
        panel_error_code: int,
        *,
        user_code_sent: bool = False,
    ) -> Elke27PanelError:
        reason = panel_error_reason(panel_error_code)
        self._log.warning(
            "Panel rejected %s: %s (error %s)",
            command_key,
            reason,
            panel_error_code,
        )
        return panel_error_from_code(panel_error_code, reason, user_code_sent=user_code_sent)

    @staticmethod
    def _payload_carried_user_code(payload: Mapping[str, Any]) -> bool:
        pin = payload.get("pin")
        if pin is None:
            return False
        if isinstance(pin, str):
            return bool(pin)
        if isinstance(pin, int) and not isinstance(pin, bool):
            return pin > 0
        return False

    def _request_max_transport_retries(self) -> int:
        return int(getattr(self._kernel, "_request_max_retries", 0))

    def _client_transport_backoff_s(self, attempt: int) -> float:
        if attempt <= 0:
            return 0.0
        max_backoff = float(getattr(self._kernel, "_request_max_backoff_s", 30.0))
        delay = 0.5 * (2 ** (attempt - 1))
        return min(delay, max_backoff)

    @staticmethod
    def _is_panel_busy_error_code(error_code: int) -> bool:
        return int(error_code) == int(PanelErrorCode.ELKERR_ZWAVE_BUSY)

    async def _sleep_transport_backoff(
        self, attempt: int, *, skip_for_disarm: bool = False
    ) -> None:
        if skip_for_disarm:
            return
        delay_s = self._client_transport_backoff_s(attempt)
        if delay_s > 0.0:
            await asyncio.sleep(delay_s)

    def _command_transport_wait_budget_s(self, per_attempt_timeout_s: float) -> float:
        return self._kernel.command_transport_wait_budget_s(per_attempt_timeout_s)

    @staticmethod
    def _asyncio_cancellation_pending() -> bool:
        task = asyncio.current_task()
        if task is None:
            return False
        return task.cancelling() > 0

    async def _await_kernel_command_response(
        self,
        *,
        seq: int,
        command_key: str,
        sent_event: asyncio.Event,
        future: asyncio.Future[Mapping[str, Any]],
        per_attempt_timeout_s: float,
        route: tuple[str, str] | None = None,
    ) -> Result[Mapping[str, Any]]:
        budget_s = self._command_transport_wait_budget_s(per_attempt_timeout_s)

        def _outcome_unknown(reason: str) -> Elke27CommandOutcomeUnknownError | None:
            # Frame confirmed sent (on_sent fired) but no reply: the panel may have
            # applied it, so report "outcome unknown" rather than a plain timeout.
            # sent_event is also set when a queued command is failed, so use the
            # kernel's record of a real on_sent confirmation.
            if route is None or not self._kernel.was_request_sent(seq):
                return None
            return Elke27CommandOutcomeUnknownError(
                route,
                f"No reply to {route[0]}.{route[1]} seq={seq} after it was sent ({reason}); "
                "outcome unknown.",
            )

        publication_fut: asyncio.Future[None] | None = None
        publication_handled = False
        msg: Mapping[str, Any] | None = None

        def _consume_done_publication_future() -> None:
            nonlocal publication_handled
            if publication_fut is None or publication_handled or not publication_fut.done():
                return
            if not publication_fut.cancelled():
                publication_fut.exception()
            publication_handled = True

        try:
            async with asyncio.timeout(budget_s):
                await sent_event.wait()
                publication_fut = self._reply_publication_by_seq.get(seq)
                publication_handled = publication_fut is None

                _consume_done_publication_future()
                while not future.done():
                    wait_on: set[asyncio.Future[Any]] = {cast(asyncio.Future[Any], future)}
                    if publication_fut is not None and not publication_handled:
                        wait_on.add(cast(asyncio.Future[Any], publication_fut))
                    done, _pending = await asyncio.wait(
                        wait_on, return_when=asyncio.FIRST_COMPLETED
                    )
                    if future in done:
                        break
                    if publication_fut is not None and publication_fut in done:
                        _consume_done_publication_future()
                _consume_done_publication_future()
                msg = future.result()
        except TimeoutError:
            if self._asyncio_cancellation_pending():
                cancel_error: BaseException = _outcome_unknown("caller cancelled") or E27Timeout(
                    f"async_execute cancelled for {command_key} seq={seq}"
                )
                self._kernel.cancel_command_transport(seq, cancel_error, drop_pending_response=True)
                raise asyncio.CancelledError() from cancel_error
            timeout_error: BaseException = _outcome_unknown("deadline") or E27Timeout(
                f"async_execute timeout waiting for {command_key} seq={seq}"
            )
            self._kernel.cancel_command_transport(seq, timeout_error)
            return _err(timeout_error)
        except asyncio.CancelledError as cancelled:
            cancel_error = _outcome_unknown("caller cancelled") or E27Timeout(
                f"async_execute cancelled for {command_key} seq={seq}"
            )
            self._kernel.cancel_command_transport(seq, cancel_error, drop_pending_response=True)
            if isinstance(cancel_error, Elke27CommandOutcomeUnknownError):
                # CancelledError must still propagate; chain the outcome for callers/logs.
                raise asyncio.CancelledError(*cancelled.args) from cancel_error
            raise
        except _CLIENT_EXCEPTIONS as exc:
            if isinstance(exc, E27Timeout):
                outcome = _outcome_unknown("reply timeout")
                if outcome is not None:
                    return _err(outcome)
            if isinstance(exc, ConnectionLost):
                return _err(self._disconnected_from_connection_lost(exc))
            detail = f"command_key={command_key} seq={seq}"
            return _err(self._normalize_error(exc, phase="execute", detail=detail))
        finally:
            self._kernel.forget_request_sent(seq)
            _consume_done_publication_future()
            consume_outcome(future)

        return _ok(cast(Mapping[str, Any], msg))

    @staticmethod
    def _disconnected_from_connection_lost(err: ConnectionLost) -> Elke27DisconnectedError:
        disconnected = Elke27DisconnectedError("Connection lost during the command.")
        disconnected.__cause__ = err
        return disconnected

    @staticmethod
    def _wire_pin_string_error(
        spec: CommandSpec, params: Mapping[str, Any]
    ) -> Elke27InvalidArgument | None:
        pin_value = params.get("pin")
        if not isinstance(pin_value, str) or not pin_value:
            return None
        try:
            signature = inspect.signature(spec.generator)
        except (TypeError, ValueError):
            return None
        pin_param = signature.parameters.get("pin")
        if pin_param is None:
            return None
        if _generator_pin_wants_int(spec.generator, pin_param) and not is_ascii_digit_string(
            pin_value
        ):
            return Elke27InvalidArgument("PIN must be a non-empty digit string.")
        return None

    def _raise_v2_command_error(self, err: BaseException) -> None:
        if isinstance(err, Elke27Error):
            raise err
        if isinstance(err, AuthorizationRequired):
            code = int(PanelErrorCode.ELKERR_NOAUTH)
            reason = panel_error_reason(code)
            self._log.warning("Panel rejected the request: %s (error %s)", reason, code)
            raise panel_error_from_code(code, reason, user_code_sent=False) from None
        if isinstance(err, E27PanelErrorResponse):
            reason = panel_error_reason(err.panel_error_code)
            self._log.warning(
                "Panel rejected %s: %s (error %s)",
                err.command_key,
                reason,
                err.panel_error_code,
            )
            raise panel_error_from_code(
                err.panel_error_code, reason, user_code_sent=False
            ) from None
        if isinstance(err, E27ProvisioningRequired):
            raise _link_required_from(err) from None
        if isinstance(err, PanelNotDisarmedError):
            raise Elke27PermissionError("This action requires all areas to be disarmed.") from None
        if isinstance(err, NotAuthenticatedError):
            raise Elke27DisconnectedError("Client is not connected.") from err
        if isinstance(err, PermissionDeniedError):
            raise Elke27PermissionError("Permission denied for this operation.") from None
        if isinstance(err, (E27AuthFailed, InvalidPinError, InvalidCredentials)):
            raise Elke27AuthError("Authentication failed for this operation.") from None
        if isinstance(err, ConnectionLost):
            raise self._disconnected_from_connection_lost(err)
        if isinstance(err, (E27Timeout, E27TransportError, TimeoutError, asyncio.TimeoutError)):
            raise Elke27TimeoutError("Operation timed out.") from None
        if isinstance(err, E27NotReady):
            raise Elke27ConnectionError("Panel not ready.") from None
        if isinstance(err, CryptoError):
            raise Elke27CryptoError("Cryptographic error.") from None
        if isinstance(err, E27ProtocolError):
            raise Elke27ProtocolErrorV2("Protocol error.") from None
        raise Elke27ProtocolErrorV2("Operation failed.") from None

    def _arm_mode_from_string(self, value: str | None) -> ArmMode | None:
        """
        Map a panel arm string to an ArmMode, warning once per client for unknown values.

        The warning goes to this client's logger (``logger=``/``config.logger_name``).
        """
        mode = Elke27Client.arm_mode_from_panel_string(value)
        if mode is not None or value is None:
            return mode
        key = value.strip().upper()
        if key in _NON_ARM_STATES or key in self._warned_arm_states:
            return None
        self._warned_arm_states.add(key)
        self._log.warning("Unknown area arm state %r; reporting arm mode as unknown", value)
        return None

    @staticmethod
    def arm_mode_from_panel_string(value: str | None) -> ArmMode | None:
        """
        Map a panel ``arm_state``/``arm_cmd_state`` string to an ArmMode.

        Values are the documented ``area.get_status`` arm_state list. ``ALARM_MEM``
        is an alarm-memory indicator, not an arm mode, so it maps to None (see
        ``AreaState.alarm_memory``). Any other unknown value maps to None and is
        never treated as disarmed; this function does not log, and the client
        warns once per connection-owning client when it sees one
        (https://github.com/mitchmitchell/elke27/issues/100).
        """
        return _arm_mode_from_panel_string(value)

    def _build_panel_info(self) -> PanelInfo:
        panel = self._kernel.state.panel
        return PanelInfo(
            mac=getattr(panel, "mac", None),
            model=panel.model,
            firmware=panel.firmware,
            application_firmware=panel.application_firmware,
            serial=panel.serial,
            panel_name=getattr(panel, "panel_name", None),
        )

    def _build_table_info(self) -> TableInfo:
        return TableInfo(
            areas=_table_elements_for_domain(self._kernel.state, "area"),
            zones=_table_elements_for_domain(self._kernel.state, "zone"),
            outputs=_table_elements_for_domain(self._kernel.state, "output"),
            lights=_table_elements_for_domain(self._kernel.state, "light"),
            barriers=_table_elements_for_domain(self._kernel.state, "barrier"),
            locks=_table_elements_for_domain(self._kernel.state, "lock"),
            tstats=_table_elements_for_domain(self._kernel.state, "tstat"),
        )

    def _build_area_map(self) -> Mapping[int, V2AreaState]:
        out: dict[int, V2AreaState] = {}
        app_version = self._kernel.state.panel.app_version
        night_supported = night_arm_supported_from_app_field(app_version)
        for area_id, area in self._kernel.state.areas.items():
            arm_value = area.arm_state or area.armed_state
            delay_state = delay_state_from_area_status(area)
            out[area_id] = V2AreaState(
                area_id=area_id,
                name=area.name,
                arm_mode=self._arm_mode_from_string(arm_value),
                arm_cmd_mode=self._arm_mode_from_string(area.arm_cmd_state),
                ee_timer=area.ee_timer,
                alarm_zone=area.alarm_zone,
                ready=_area_ready(area.ready, area.ready_status),
                alarm_active=area_alarm_active(area),
                chime=area.chime,
                ready_status=area.ready_status,
                alarm_memory=_area_alarm_memory(area.alarm_mem, arm_value),
                trouble_status=area.trouble_status,
                night_arm_supported=night_supported,
                delay_state=delay_state,
            )
        return types_mod.MappingProxyType(out)

    def _build_zone_map(self) -> Mapping[int, V2ZoneState]:
        out: dict[int, V2ZoneState] = {}
        for zone_id, zone in self._kernel.state.zones.items():
            out[zone_id] = V2ZoneState(
                zone_id=zone_id,
                name=zone.name,
                area_id=zone.area_id,
                open=zone.violated,
                bypassed=zone.bypassed,
                trouble=zone.trouble,
                alarm=zone.alarm,
                tamper=zone.tamper,
                low_battery=zone.low_battery,
            )
        return types_mod.MappingProxyType(out)

    def _build_zone_definitions(self) -> Mapping[int, ZoneDefinition]:
        out: dict[int, ZoneDefinition] = {}
        state = self._kernel.state
        for zone_id, zone in state.zones.items():
            definition = _resolve_zone_definition(state, zone.definition)
            zone_type = None
            kind = None
            zone_type_val = zone.attribs.get("zone_type") or zone.attribs.get("type")
            if isinstance(zone_type_val, str):
                zone_type = zone_type_val
            kind_val = zone.attribs.get("kind")
            if isinstance(kind_val, str):
                kind = kind_val
            out[zone_id] = ZoneDefinition(
                zone_id=zone_id,
                name=zone.name,
                definition=definition,
                zone_type=zone_type,
                kind=kind,
            )
        return types_mod.MappingProxyType(out)

    def _build_output_map(self) -> Mapping[int, V2OutputState]:
        out: dict[int, V2OutputState] = {}
        for output_id, output in self._kernel.state.outputs.items():
            out[output_id] = V2OutputState(
                output_id=output_id,
                name=output.name,
                state=output.on,
            )
        return types_mod.MappingProxyType(out)

    def _build_output_definitions(self) -> Mapping[int, OutputDefinition]:
        out: dict[int, OutputDefinition] = {}
        for output_id, output in self._kernel.state.outputs.items():
            out[output_id] = OutputDefinition(
                output_id=output_id,
                name=output.name,
            )
        return types_mod.MappingProxyType(out)

    def _build_light_map(self) -> Mapping[int, V2LightState]:
        out: dict[int, V2LightState] = {}
        lights = getattr(self._kernel.state, "lights", {})
        if isinstance(lights, Mapping):
            for light_id, light in lights.items():
                if not isinstance(light_id, int):
                    continue
                out[light_id] = V2LightState(
                    light_id=light_id,
                    name=getattr(light, "name", None),
                    state=getattr(light, "on", None),
                    level=getattr(light, "level", None),
                )
        return types_mod.MappingProxyType(out)

    def _build_barrier_map(self) -> Mapping[int, V2BarrierState]:
        out: dict[int, V2BarrierState] = {}
        for barrier_id, barrier in self._kernel.state.barriers.items():
            out[barrier_id] = _v2_barrier_from_state(barrier_id, barrier)
        return types_mod.MappingProxyType(out)

    def _build_lock_map(self) -> Mapping[int, V2LockState]:
        out: dict[int, V2LockState] = {}
        locks = getattr(self._kernel.state, "locks", {})
        if isinstance(locks, Mapping):
            for lock_id, lock in locks.items():
                if not isinstance(lock_id, int):
                    continue
                out[lock_id] = V2LockState(
                    lock_id=lock_id,
                    name=getattr(lock, "name", None),
                    status=getattr(lock, "status", None),
                    locked=getattr(lock, "locked", None),
                )
        return types_mod.MappingProxyType(out)

    def _build_thermostat_map(self) -> Mapping[int, V2ThermostatState]:
        out: dict[int, V2ThermostatState] = {}
        tstats = getattr(self._kernel.state, "tstats", {})
        if isinstance(tstats, Mapping):
            for tstat_id, tstat in tstats.items():
                if not isinstance(tstat_id, int):
                    continue
                prec = getattr(tstat, "prec", None)
                out[tstat_id] = V2ThermostatState(
                    tstat_id=tstat_id,
                    name=getattr(tstat, "name", None),
                    temperature=decode_tstat_value(getattr(tstat, "temperature", None), prec, 0),
                    cool_setpoint=decode_tstat_value(
                        getattr(tstat, "cool_setpoint", None), prec, 1
                    ),
                    heat_setpoint=decode_tstat_value(
                        getattr(tstat, "heat_setpoint", None), prec, 2
                    ),
                    mode=getattr(tstat, "mode", None),
                    fan_mode=getattr(tstat, "fan_mode", None),
                    humidity=decode_tstat_value(getattr(tstat, "humidity", None), prec, 3),
                )
        return types_mod.MappingProxyType(out)

    def _snapshot_stale_view(self) -> tuple[bool, frozenset[int], frozenset[int]]:
        stale_area_ids = frozenset(self._stale_area_ids)
        stale_zone_ids = frozenset(self._stale_zone_ids)
        return bool(stale_area_ids or stale_zone_ids), stale_area_ids, stale_zone_ids

    def _apply_stale_clears_from_event(self, evt: Event) -> bool:
        """Clear per-entity stale ids from successful status coverage events.

        Uses only the entity id on ``AreaStatusUpdated`` / ``ZoneStatusUpdated``
        (and ``ZonesStatusBulkUpdated.updated_ids``). ``changed_fields`` is never
        consulted; handlers emit these events on every successful ``get_status``
        reply, including when reconcile made no state changes.
        """
        before_areas = frozenset(self._stale_area_ids)
        before_zones = frozenset(self._stale_zone_ids)
        if isinstance(evt, AreaStatusUpdated):
            if evt.status_confirmed:
                self._stale_area_ids.discard(evt.area_id)
        elif isinstance(evt, ZoneStatusUpdated):
            if evt.status_confirmed:
                self._stale_zone_ids.discard(evt.zone_id)
        elif isinstance(evt, ZonesStatusBulkUpdated):
            self._stale_zone_ids.difference_update(evt.updated_ids)
        return (before_areas, before_zones) != (
            frozenset(self._stale_area_ids),
            frozenset(self._stale_zone_ids),
        )

    def _clear_all_entity_stale(self) -> None:
        self._stale_area_ids.clear()
        self._stale_zone_ids.clear()

    def _notify_snapshot_listeners(self) -> None:
        snap = self._snapshot
        timestamp = datetime.now(UTC)
        v2_evt = Elke27Event(
            event_type=EventType.PANEL,
            data={"snapshot_version": snap.version, "stale": snap.stale},
            seq=snap.version,
            timestamp=timestamp,
            raw_type="snapshot_updated",
        )
        self._enqueue_event(v2_evt)
        if not self._subscriber_lock.acquire(timeout=30.0):
            return
        try:
            callbacks = list(self._subscriber_callbacks)
        finally:
            self._subscriber_lock.release()
        for cb in callbacks:
            try:
                cb(v2_evt)
            except Exception as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
                exc_type = type(exc)
                if exc_type not in self._subscriber_error_types:
                    self._subscriber_error_types.add(exc_type)
                    self._log.warning("Subscriber callback failed: %s", exc_type.__name__)

    def _replace_snapshot(
        self,
        *,
        panel_info: PanelInfo | None = None,
        table_info: TableInfo | None = None,
        areas: Mapping[int, V2AreaState] | None = None,
        zones: Mapping[int, V2ZoneState] | None = None,
        zone_definitions: Mapping[int, ZoneDefinition] | None = None,
        outputs: Mapping[int, V2OutputState] | None = None,
        output_definitions: Mapping[int, OutputDefinition] | None = None,
        lights: Mapping[int, V2LightState] | None = None,
        barriers: Mapping[int, V2BarrierState] | None = None,
        locks: Mapping[int, V2LockState] | None = None,
        thermostats: Mapping[int, V2ThermostatState] | None = None,
    ) -> None:
        self._snapshot_version += 1
        now = datetime.now(UTC)
        stale_flag, stale_area_ids, stale_zone_ids = self._snapshot_stale_view()
        self._snapshot = PanelSnapshot(
            panel=panel_info or self._snapshot.panel,
            table_info=table_info or self._snapshot.table_info,
            areas=areas or self._snapshot.areas,
            zones=zones or self._snapshot.zones,
            zone_definitions=zone_definitions or self._snapshot.zone_definitions,
            outputs=outputs or self._snapshot.outputs,
            output_definitions=output_definitions or self._snapshot.output_definitions,
            lights=lights or self._snapshot.lights,
            barriers=barriers or self._snapshot.barriers,
            locks=locks or self._snapshot.locks,
            thermostats=thermostats or self._snapshot.thermostats,
            version=self._snapshot_version,
            updated_at=now,
            stale=stale_flag,
            stale_area_ids=stale_area_ids,
            stale_zone_ids=stale_zone_ids,
            inventory=self._stamp_inventory(),
        )
        self._maybe_set_ready()

    def _restamp_inventory(self) -> None:
        if self._snapshot.inventory is not None:
            self._replace_snapshot()

    def _stamp_inventory(self) -> PanelInventory | None:
        if not self.is_ready:
            self._inventory_stamp = None
            return None
        inv = self._kernel.state.inventory
        prior = self._inventory_stamp
        fixed = (
            prior
            if prior is not None
            else PanelInventory(
                areas=frozenset(inv.configured_areas),
                zones=frozenset(inv.configured_zones),
                outputs=frozenset(inv.configured_outputs),
            )
        )
        self._inventory_stamp = dc_replace(
            fixed,
            lights=_stamp_domain(
                fixed.lights, inv.configured_lights, inv.configured_lights_complete
            ),
            barriers=_stamp_domain(
                fixed.barriers, inv.configured_barriers, inv.configured_barriers_complete
            ),
            locks=_stamp_domain(fixed.locks, inv.configured_locks, inv.configured_locks_complete),
            thermostats=_stamp_domain(
                fixed.thermostats, inv.configured_tstats, inv.configured_tstats_complete
            ),
        )
        return self._inventory_stamp

    def _mark_area_stale(self, area_id: int) -> None:
        if area_id in self._stale_area_ids:
            return
        self._stale_area_ids.add(area_id)
        self._replace_snapshot(
            panel_info=self._snapshot.panel,
            table_info=self._snapshot.table_info,
            areas=self._snapshot.areas,
            zones=self._snapshot.zones,
            zone_definitions=self._snapshot.zone_definitions,
            outputs=self._snapshot.outputs,
            output_definitions=self._snapshot.output_definitions,
            lights=self._snapshot.lights,
            barriers=self._snapshot.barriers,
            locks=self._snapshot.locks,
            thermostats=self._snapshot.thermostats,
        )
        self._notify_snapshot_listeners()

    def _mark_zone_stale(self, zone_id: int) -> None:
        if zone_id in self._stale_zone_ids:
            return
        self._stale_zone_ids.add(zone_id)
        self._replace_snapshot(
            panel_info=self._snapshot.panel,
            table_info=self._snapshot.table_info,
            areas=self._snapshot.areas,
            zones=self._snapshot.zones,
            zone_definitions=self._snapshot.zone_definitions,
            outputs=self._snapshot.outputs,
            output_definitions=self._snapshot.output_definitions,
            lights=self._snapshot.lights,
            barriers=self._snapshot.barriers,
            locks=self._snapshot.locks,
            thermostats=self._snapshot.thermostats,
        )
        self._notify_snapshot_listeners()

    def _bootstrap_ready(self) -> bool:
        return all(self._inventory_ready.values()) and all(self._status_ready.values())

    def _maybe_set_ready(self) -> None:
        if self.is_ready and not self._ready_event.is_set():
            if self._snapshot.inventory is None:
                self._replace_snapshot()
                return
            self._ready_event.set()

    def _reset_ready_event(self) -> None:
        self._ready_event = asyncio.Event()

    def _reset_bootstrap_state(self) -> None:
        clear_all_area_exit_delay_pending(self._kernel.state)
        self._inventory_ready = {"area": False, "zone": False, "output": False}
        self._status_pending = {"area": set(), "zone": set(), "output": set()}
        self._status_ready = {"area": False, "zone": False, "output": False}
        self._reset_ready_event()
        if self._snapshot.version != 0:
            self._replace_snapshot(areas=self._build_area_map())

    def _mark_inventory_ready(self, domain: str) -> None:
        if self._inventory_ready.get(domain):
            return
        self._inventory_ready[domain] = True
        inv = self._kernel.state.inventory
        if domain == "area":
            configured = inv.configured_areas
        elif domain == "zone":
            configured = inv.configured_zones
        else:
            configured = inv.configured_outputs
        pending = self._status_pending[domain]
        pending.clear()
        pending.update(configured)
        if not pending:
            self._status_ready[domain] = True
            self._maybe_set_ready()
            return
        self._status_ready[domain] = False
        self._queue_bootstrap_attribs(domain)
        self._request_initial_statuses(domain, pending)

    def _request_initial_statuses(self, domain: str, ids: set[int]) -> None:
        if domain == "area":
            for area_id in sorted(ids):
                try:
                    self._kernel.request(("area", "get_status"), area_id=area_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
            return
        if domain == "zone":
            for zone_id in sorted(ids):
                try:
                    self._kernel.request(("zone", "get_status"), zone_id=zone_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
            return
        if domain == "output":
            for output_id in sorted(ids):
                try:
                    self._kernel.request(("output", "get_status"), output_id=output_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
            return
        if domain == "light":
            for light_id in sorted(ids):
                try:
                    self._kernel.request(("light", "get_status"), light_id=light_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
            return
        if domain == "barrier":
            for barrier_id in sorted(ids):
                try:
                    self._kernel.request(("barrier", "get_status"), barrier_id=barrier_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
            return
        if domain == "lock":
            for lock_id in sorted(ids):
                try:
                    self._kernel.request(("lock", "get_status"), lock_id=lock_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
            return
        if domain == "tstat":
            for tstat_id in sorted(ids):
                try:
                    self._kernel.request(("tstat", "get_status"), tstat_id=tstat_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
            return

    def _queue_bootstrap_attribs(self, domain: str) -> None:
        inv = self._kernel.state.inventory
        if domain == "area" and inv.configured_areas:
            for area_id in sorted(inv.configured_areas):
                try:
                    self._kernel.request(("area", "get_attribs"), area_id=area_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
        elif domain == "zone" and inv.configured_zones:
            for zone_id in sorted(inv.configured_zones):
                try:
                    self._kernel.request(("zone", "get_attribs"), zone_id=zone_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
        elif domain == "output" and inv.configured_outputs:
            for output_id in sorted(inv.configured_outputs):
                try:
                    self._kernel.request(("output", "get_attribs"), output_id=output_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
        elif domain == "light" and inv.configured_lights:
            for light_id in sorted(inv.configured_lights):
                try:
                    self._kernel.request(("light", "get_attribs"), light_id=light_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
        elif domain == "barrier" and inv.configured_barriers:
            for barrier_id in sorted(inv.configured_barriers):
                try:
                    self._kernel.request(("barrier", "get_attribs"), barrier_id=barrier_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
        elif domain == "lock" and inv.configured_locks:
            for lock_id in sorted(inv.configured_locks):
                try:
                    self._kernel.request(("lock", "get_attribs"), lock_id=lock_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
        elif domain == "tstat" and inv.configured_tstats:
            for tstat_id in sorted(inv.configured_tstats):
                try:
                    self._kernel.request(("tstat", "get_attribs"), tstat_id=tstat_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
        elif domain == "user" and inv.configured_users:
            for user_id in sorted(inv.configured_users):
                try:
                    self._kernel.request(("user", "get_attribs"), user_id=user_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue
        elif domain == "keypad" and inv.configured_keypads:
            for keypad_id in sorted(inv.configured_keypads):
                try:
                    self._kernel.request(("keypad", "get_attribs"), keypad_id=keypad_id)
                except (E27Error, KeyError, RuntimeError, TypeError, ValueError):
                    continue

    def _refresh_bypassed_zones_for_area(self, area_id: int) -> None:
        if area_id < 1:
            return
        requested = 0
        for zone in self._kernel.state.zones.values():
            if zone.area_id == area_id and zone.bypassed is True:
                self._safe_request(("zone", "get_status"), zone_id=zone.zone_id)
                requested += 1
        if requested and self._log.isEnabledFor(logging.DEBUG):
            self._log.debug(
                "Requested zone.get_status for %s bypassed zones in area_id=%s",
                requested,
                area_id,
            )

    def _refresh_unbypassed_zones_for_area(self, area_id: int) -> None:
        if area_id < 1:
            return
        requested = 0
        for zone in self._kernel.state.zones.values():
            if zone.area_id == area_id and zone.bypassed is not True:
                self._safe_request(("zone", "get_status"), zone_id=zone.zone_id)
                requested += 1
        if requested and self._log.isEnabledFor(logging.DEBUG):
            self._log.debug(
                "Requested zone.get_status for %s non-bypassed zones in area_id=%s",
                requested,
                area_id,
            )

    def _refresh_all_zone_statuses_for_bypass_change(self, area_id: int) -> None:
        if area_id < 1:
            return
        self._safe_request(("zone", "get_all_zones_status"))

    @staticmethod
    def _command_reply_includes_confirmed_status(
        command_key: str, response_payload: Mapping[str, Any] | None
    ) -> bool:
        if response_payload is None:
            return False
        if command_key == "area_set_arm_state":
            return "arm_state" in response_payload or "armed_state" in response_payload
        if command_key == "zone_set_status":
            return "BYPASSED" in response_payload or "bypassed" in response_payload
        return False

    async def _refresh_snapshot_from_panel_status(
        self,
        command_key: str,
        params: Mapping[str, Any],
        *,
        timeout_s: float | None,
    ) -> Result[Mapping[str, Any]] | None:
        """Pull a fresh entity status from the panel after a successful write."""
        if command_key == "area_set_arm_state":
            area_id = params.get("area_id")
            if not isinstance(area_id, int) or area_id < 1:
                return None
            return await self.async_execute("area_get_status", area_id=area_id, timeout_s=timeout_s)
        if command_key == "zone_set_status":
            zone_id = params.get("zone_id")
            if not isinstance(zone_id, int) or zone_id < 1:
                return None
            return await self.async_execute("zone_get_status", zone_id=zone_id, timeout_s=timeout_s)
        return None

    async def _status_refresh_after_successful_write(
        self,
        command_key: str,
        params: Mapping[str, Any],
        response_payload: Mapping[str, Any] | None,
        *,
        timeout_s: float | None,
    ) -> bool | None:
        """Return refresh outcome: None if not applicable, else whether refresh succeeded."""
        if command_key not in {"area_set_arm_state", "zone_set_status"}:
            return None
        if self._command_reply_includes_confirmed_status(command_key, response_payload):
            return True
        refresh_result: Result[Mapping[str, Any]] | None
        if timeout_s is not None and timeout_s <= 0:
            # No budget left before the command deadline; don't start a read.
            refresh_result = _err(
                E27Timeout(f"No time left before command deadline to refresh {command_key}")
            )
        else:
            try:
                # Hard cap: the refresh's own transport retries must not extend
                # past what is left of the write command's budget.
                async with asyncio.timeout(timeout_s):
                    refresh_result = await self._refresh_snapshot_from_panel_status(
                        command_key, params, timeout_s=timeout_s
                    )
            except TimeoutError:
                refresh_result = _err(
                    E27Timeout(f"Follow-up status read for {command_key} hit the command deadline")
                )
        if refresh_result is None:
            return None
        if refresh_result.ok:
            return True
        err = refresh_result.error
        self._log.warning(
            "Panel accepted %s but follow-up status read failed: %s",
            command_key,
            type(err).__name__ if err is not None else "unknown",
        )
        self._mark_write_target_stale(command_key, params)
        return False

    _REPLY_PUBLICATION_COMMANDS = frozenset(REPLY_PUBLICATION_COMMAND_KEYS)

    _DISPATCH_COMPLETE_PUBLICATION_ROUTES = frozenset(
        (COMMANDS[key].domain, COMMANDS[key].command)
        for key in REPLY_PUBLICATION_COMMAND_KEYS
        if COMMANDS[key].command.startswith("get_")
    )

    _LOOP_CLOSED_DURING_CROSS_THREAD_SCHEDULE: tuple[type[BaseException], ...] = (RuntimeError,)

    @staticmethod
    def _reply_publication_qualifies(evt: Event) -> bool:
        if isinstance(evt, AreaStatusUpdated):
            return evt.status_confirmed
        if isinstance(evt, ZoneStatusUpdated):
            return evt.status_confirmed
        if isinstance(evt, ZonesStatusBulkUpdated):
            return True
        return False

    def _on_kernel_dispatch_response(
        self, reply_seq: int, route: tuple[str, str], _handled: bool
    ) -> None:
        if route not in self._DISPATCH_COMPLETE_PUBLICATION_ROUTES:
            return
        if self._event_loop is None:
            return
        with contextlib.suppress(*self._LOOP_CLOSED_DURING_CROSS_THREAD_SCHEDULE):
            self._event_loop.call_soon_threadsafe(
                self._complete_dispatch_only_reply_publication, reply_seq
            )

    def _replace_snapshot_for_reply_publication(self, reply_seq: int | None) -> None:
        try:
            self._replace_snapshot(
                panel_info=self._build_panel_info(),
                table_info=self._build_table_info(),
                areas=self._build_area_map(),
                zones=self._build_zone_map(),
                zone_definitions=self._build_zone_definitions(),
                outputs=self._build_output_map(),
                output_definitions=self._build_output_definitions(),
                lights=self._build_light_map(),
                barriers=self._build_barrier_map(),
                locks=self._build_lock_map(),
                thermostats=self._build_thermostat_map(),
            )
        except Exception as snapshot_replace_failed:
            if reply_seq is not None:
                self._fail_reply_publication(
                    reply_seq,
                    Elke27SnapshotPublicationError(
                        "Snapshot replace failed during reply publication."
                    ),
                )
            raise snapshot_replace_failed

    def _complete_dispatch_only_reply_publication(self, reply_seq: int) -> None:
        fut = self._reply_publication_by_seq.get(reply_seq)
        if fut is None or fut.done():
            return
        self._replace_snapshot_for_reply_publication(reply_seq)
        self._complete_reply_publication(reply_seq)

    def _begin_reply_publication_command(
        self,
        reply_seq: int,
        expected_route: tuple[str, str] | None,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self._reply_publication_by_seq[reply_seq] = loop.create_future()
        self._kernel.register_dispatch_correlation(reply_seq, expected_route)

    def _send_tracked_request(
        self,
        future: asyncio.Future[Mapping[str, Any]],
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
    ) -> None:
        try:
            self._kernel.send_request_with_seq(
                seq,
                domain,
                name,
                payload,
                pending=pending,
                opaque=opaque,
                expected_route=expected_route,
                priority=priority,
                timeout_s=timeout_s,
            )
        except BaseException:
            self._kernel.pending_responses.drop(seq)
            consume_outcome(future)
            raise

    def _release_reply_publication_command(self, reply_seq: int) -> None:
        fut = self._reply_publication_by_seq.pop(reply_seq, None)
        if fut is not None:
            fut.cancel()
            consume_outcome(fut)
        self._kernel.drop_dispatch_correlation(reply_seq)

    def _complete_reply_publication(self, reply_seq: int) -> None:
        fut = self._reply_publication_by_seq.get(reply_seq)
        if fut is not None and not fut.done():
            fut.set_result(None)

    def _fail_reply_publication(self, reply_seq: int, exc: BaseException) -> None:
        fut = self._reply_publication_by_seq.get(reply_seq)
        if fut is not None and not fut.done():
            fut.set_exception(exc)

    def _fail_all_reply_publication_waiters(self, exc: BaseException) -> None:
        for fut in self._reply_publication_by_seq.values():
            if not fut.done():
                fut.set_exception(exc)

    def _command_needs_reply_publication_wait(
        self, command_key: str, response_payload: Mapping[str, Any] | None
    ) -> bool:
        if command_key not in self._REPLY_PUBLICATION_COMMANDS:
            return False
        if command_key in {"area_set_arm_state", "zone_set_status"}:
            return self._command_reply_includes_confirmed_status(command_key, response_payload)
        return True

    async def _await_reply_snapshot_publication(self, reply_seq: int, *, deadline: float) -> bool:
        """Wait until the reply for ``reply_seq`` is published into ``get_snapshot()``.

        Returns ``True`` once published and ``False`` (after a WARNING) if the
        command deadline passes first (#147). A failed publication still raises
        ``Elke27DisconnectedError`` or ``Elke27SnapshotPublicationError``.
        """
        fut = self._reply_publication_by_seq[reply_seq]
        if fut.done():
            fut.result()
            return True
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining > 0:
            try:
                await asyncio.wait_for(fut, timeout=remaining)
            except TimeoutError:
                pass
            else:
                return True
        self._log.warning(
            "Timed out waiting for reply seq=%s snapshot publication",
            reply_seq,
        )
        return False

    def _mark_write_target_stale(self, command_key: str, params: Mapping[str, Any]) -> None:
        """Mark the area or zone a write targeted as stale until a confirmed status lands."""
        if command_key == "area_set_arm_state":
            area_id = params.get("area_id")
            if isinstance(area_id, int) and area_id > 0:
                self._mark_area_stale(area_id)
        elif command_key == "zone_set_status":
            zone_id = params.get("zone_id")
            if isinstance(zone_id, int) and zone_id > 0:
                self._mark_zone_stale(zone_id)

    def _record_local_zone_bypass(self, zone_id: int) -> None:
        zone = self._kernel.state.zones.get(zone_id)
        if zone is None or zone.area_id is None:
            return
        self._pending_bypass_by_area[zone.area_id] = self._kernel.now()

    def _should_suppress_area_bypass_refresh(self, area_id: int) -> bool:
        ts = self._pending_bypass_by_area.get(area_id)
        if ts is None:
            return False
        now = self._kernel.now()
        if now - ts <= 5.0:
            return True
        self._pending_bypass_by_area.pop(area_id, None)
        return False

    def _mark_status_seen(self, domain: str, ids: Iterable[int]) -> None:
        pending = self._status_pending.get(domain)
        if pending is None:
            return
        pending.difference_update(ids)
        if not pending:
            self._status_ready[domain] = True
        self._maybe_set_ready()

    def _enqueue_event(self, event: Elke27Event) -> None:
        if self._event_queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._event_queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._event_queue.put_nowait(event)

    def _signal_event_stream_end(self) -> None:
        sentinel: Elke27Event | None = None
        if self._event_queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._event_queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._event_queue.put_nowait(sentinel)

    def _map_event_type(self, evt: Event) -> EventType:
        if evt.kind == ConnectionStateChanged.KIND:
            return EventType.CONNECTION
        if "area" in evt.kind:
            return EventType.AREA
        if "zone" in evt.kind:
            return EventType.ZONE
        if "output" in evt.kind:
            return EventType.OUTPUT
        if "light" in evt.kind or "lock" in evt.kind or "barrier" in evt.kind:
            return EventType.OUTPUT
        if "panel" in evt.kind or "table_info" in evt.kind or "csm" in evt.kind:
            return EventType.PANEL
        return EventType.SYSTEM

    def _next_event_seq(self, evt: Event) -> int:
        session_id = evt.session_id
        if session_id != self._event_session_id:
            self._event_session_id = session_id
            self._event_seq_counter = 0
        if isinstance(evt.seq, int) and evt.seq >= 0:
            return evt.seq
        self._event_seq_counter += 1
        return self._event_seq_counter

    def _handle_kernel_event(self, evt: Event) -> None:
        event_type = self._map_event_type(evt)
        data = redact_for_diagnostics(asdict(evt))
        seq = self._next_event_seq(evt)
        timestamp = datetime.now(UTC)
        reconnect_window_s = 600.0

        if isinstance(evt, ConnectionStateChanged):
            if evt.connected:
                self._clear_all_entity_stale()
                if self._connection_lost_logged:
                    self._log.info(
                        "Panel connection restored (reason=%s error_type=%s)",
                        evt.reason,
                        evt.error_type,
                    )
                self._connection_lost_logged = False
                last_disconnect_at = self._last_disconnect_at
                if last_disconnect_at is not None:
                    # Opt-in re-auth runs on every reconnect; the 600 s window
                    # below only decides the CSM refresh.
                    reauth_pin = self._take_reauth_pin()
                    if reauth_pin is not None:
                        self._start_reauth(reauth_pin)
                    disconnect_age = self._now_monotonic() - last_disconnect_at
                    if disconnect_age <= reconnect_window_s:
                        self._safe_request(("zone", "get_all_zones_status"))
                        self._awaiting_reconnect_csm_check = False
                        self._reconnect_csm_snapshot = None
                    else:
                        self._awaiting_reconnect_csm_check = True
                        if self._reconnect_csm_snapshot is None:
                            self._reconnect_csm_snapshot = self._kernel.state.csm_snapshot
                        with contextlib.suppress(Exception):
                            self._kernel.request_csm_refresh(auth_pin=None)
                ready_evt = Elke27Event(
                    event_type=EventType.READY,
                    data={"connected": True},
                    seq=seq,
                    timestamp=timestamp,
                    raw_type=evt.kind,
                )
                self._enqueue_event(ready_evt)
                self._replace_snapshot(
                    panel_info=self._build_panel_info(),
                    table_info=self._build_table_info(),
                    areas=self._build_area_map(),
                    zones=self._build_zone_map(),
                    zone_definitions=self._build_zone_definitions(),
                    outputs=self._build_output_map(),
                    output_definitions=self._build_output_definitions(),
                    lights=self._build_light_map(),
                    barriers=self._build_barrier_map(),
                    locks=self._build_lock_map(),
                    thermostats=self._build_thermostat_map(),
                )
            else:
                # Log a real link loss once per drop; a deliberate close
                # (unload/disable/reconnect teardown) is expected, so debug only.
                # A HELLO refusal on connect was never an established session and
                # hello.py already logged it at WARNING: no "connection lost" too.
                if evt.reason == "closed" or self._connection_lost_logged or evt.hello_refused:
                    self._log.debug(
                        "Panel connection closed (reason=%s error_type=%s)",
                        evt.reason,
                        evt.error_type,
                    )
                else:
                    self._log.warning(
                        "Panel connection lost (reason=%s error_type=%s err_msg=%s)",
                        evt.reason,
                        evt.error_type,
                        evt.err_msg,
                    )
                    self._connection_lost_logged = True
                self._last_disconnect_at = self._now_monotonic()
                # Any re-auth still in flight belongs to the session that just ended.
                if self._cancel_reauth() and evt.reason != "closed":
                    # Its one-shot PIN is not restored (D4), so later reconnects send
                    # no authenticate until the caller authenticates again.
                    self._log.warning(
                        "Re-authentication after reconnect cancelled by a link drop; "
                        "not resending until the next accepted authenticate"
                    )
                self._authenticated = False
                self._connected = False
                if evt.reason == "closed" or not self._reauth_on_reconnect:
                    self._forget_auth_pin()
                self._reconnect_csm_snapshot = self._kernel.state.csm_snapshot
                self._awaiting_reconnect_csm_check = False
                disconnected_evt = Elke27Event(
                    event_type=EventType.DISCONNECTED,
                    data={
                        "connected": False,
                        "reason": evt.reason,
                        "error_type": evt.error_type,
                        "err_msg": evt.err_msg,
                    },
                    seq=seq,
                    timestamp=timestamp,
                    raw_type=evt.kind,
                )
                self._enqueue_event(disconnected_evt)
                self._signal_event_stream_end()
                self._fail_all_reply_publication_waiters(
                    Elke27DisconnectedError(
                        "Connection lost while waiting for snapshot publication."
                    )
                )
                self._reset_bootstrap_state()

        v2_evt = Elke27Event(
            event_type=event_type,
            data=data,
            seq=seq,
            timestamp=timestamp,
            raw_type=evt.kind,
        )
        self._enqueue_event(v2_evt)

        if isinstance(evt, AreaConfiguredInventoryReady):
            self._mark_inventory_ready("area")
        elif isinstance(evt, ZoneConfiguredInventoryReady):
            self._mark_inventory_ready("zone")
        elif isinstance(evt, OutputConfiguredInventoryReady):
            self._mark_inventory_ready("output")
        elif isinstance(evt, LightConfiguredInventoryReady):
            self._queue_bootstrap_attribs("light")
            self._request_initial_statuses(
                "light", set(self._kernel.state.inventory.configured_lights)
            )
            self._restamp_inventory()
        elif isinstance(evt, BarrierConfiguredInventoryReady):
            self._queue_bootstrap_attribs("barrier")
            self._request_initial_statuses(
                "barrier", set(self._kernel.state.inventory.configured_barriers)
            )
            self._restamp_inventory()
        elif isinstance(evt, LockConfiguredInventoryReady):
            self._queue_bootstrap_attribs("lock")
            self._request_initial_statuses(
                "lock", set(self._kernel.state.inventory.configured_locks)
            )
            self._restamp_inventory()
        elif isinstance(evt, TstatConfiguredInventoryReady):
            self._queue_bootstrap_attribs("tstat")
            self._request_initial_statuses(
                "tstat", set(self._kernel.state.inventory.configured_tstats)
            )
            self._restamp_inventory()
        elif isinstance(evt, UserConfiguredInventoryReady):
            self._queue_bootstrap_attribs("user")
        elif isinstance(evt, KeypadConfiguredInventoryReady):
            self._queue_bootstrap_attribs("keypad")
        elif isinstance(evt, AreaStatusUpdated):
            self._mark_status_seen("area", [evt.area_id])
            # Only poll zones when the area bypass flag actually changed; an
            # unchanged AreaStatusUpdated (emitted on every status reply since #29)
            # must not trigger a full zone poll after each arm/disarm.
            if evt.area_id in self._arm_write_inflight_area_ids:
                # #29 write path (set_arm_state reply + follow-up get_status): an
                # unchanged event must not trigger a full zone poll each arm/disarm.
                if "bypass" in evt.changed_fields and not (
                    self._should_suppress_area_bypass_refresh(evt.area_id)
                ):
                    self._refresh_all_zone_statuses_for_bypass_change(evt.area_id)
            elif not evt.changed_fields:
                # Main's rule: an unchanged status reply/broadcast may hide missed
                # zone updates, so re-read all zone statuses.
                self._refresh_all_zone_statuses_for_bypass_change(evt.area_id)
            if "num_bypassed_zones" in evt.changed_fields:
                suppress_refresh = self._should_suppress_area_bypass_refresh(evt.area_id)
                area = self._kernel.state.areas.get(evt.area_id)
                if (
                    area is not None
                    and not suppress_refresh
                    and area.num_bypassed_zones is not None
                ):
                    self._log.debug(
                        "Area %s bypass count changed; no refresh (packet loss fix)",
                        evt.area_id,
                    )
        elif isinstance(evt, AreaTroublesUpdated):
            # Defensive: unexpected broadcasts can hide missed zone status updates.
            if getattr(evt, "classification", None) == "BROADCAST":
                if isinstance(evt.area_id, int):
                    self._log.debug("Area %s troubles broadcast received", evt.area_id)
                    self._refresh_all_zone_statuses_for_bypass_change(evt.area_id)
        elif isinstance(evt, ZoneStatusUpdated):
            self._mark_status_seen("zone", [evt.zone_id])
        elif isinstance(evt, ZonesStatusBulkUpdated):
            self._mark_status_seen("zone", evt.updated_ids)
        elif isinstance(evt, OutputStatusUpdated):
            self._mark_status_seen("output", [evt.output_id])
        elif isinstance(evt, OutputsStatusBulkUpdated):
            self._mark_status_seen("output", evt.updated_ids)
        elif isinstance(evt, LightStatusUpdated):
            pass
        elif isinstance(evt, BarrierStatusUpdated):
            pass
        elif isinstance(evt, LockStatusUpdated):
            pass
        elif isinstance(evt, TstatStatusUpdated):
            pass
        elif isinstance(evt, CsmSnapshotUpdated):
            if self._awaiting_reconnect_csm_check:
                baseline = self._reconnect_csm_snapshot
                snapshot = evt.snapshot
                changed = True
                if baseline is not None:
                    changed = dict(baseline.domain_csms) != dict(snapshot.domain_csms) or dict(
                        baseline.table_csms
                    ) != dict(snapshot.table_csms)
                if changed:
                    self._safe_request(("zone", "get_all_zones_status"))
                self._awaiting_reconnect_csm_check = False
                self._reconnect_csm_snapshot = None

        if evt.kind in {
            PanelVersionInfoUpdated.KIND,
            PanelAttribsUpdated.KIND,
            AreaTableInfoUpdated.KIND,
            ZoneTableInfoUpdated.KIND,
            OutputTableInfoUpdated.KIND,
            LightTableInfoUpdated.KIND,
            BarrierTableInfoUpdated.KIND,
            LockTableInfoUpdated.KIND,
            TstatTableInfoUpdated.KIND,
            AreaStatusUpdated.KIND,
            AreaAttribsUpdated.KIND,
            ZoneAttribsUpdated.KIND,
            ZoneDefsUpdated.KIND,
            ZoneDefFlagsUpdated.KIND,
            ZonesStatusBulkUpdated.KIND,
            OutputStatusUpdated.KIND,
            OutputsStatusBulkUpdated.KIND,
            LightStatusUpdated.KIND,
            BarrierStatusUpdated.KIND,
            LockStatusUpdated.KIND,
            TstatStatusUpdated.KIND,
            ZoneStatusUpdated.KIND,
        }:
            reply_seq_to_publish: int | None = None
            if isinstance(evt, (AreaStatusUpdated, ZoneStatusUpdated, ZonesStatusBulkUpdated)):
                self._apply_stale_clears_from_event(evt)
                if self._reply_publication_qualifies(evt) and isinstance(evt.seq, int):
                    reply_seq_to_publish = evt.seq
            self._replace_snapshot_for_reply_publication(reply_seq_to_publish)
            if reply_seq_to_publish is not None:
                self._complete_reply_publication(reply_seq_to_publish)
        self._maybe_set_ready()

        if not self._subscriber_lock.acquire(timeout=30.0):
            return
        try:
            callbacks = list(self._subscriber_callbacks)
            typed_callbacks = list(self._typed_subscriber_callbacks)
        finally:
            self._subscriber_lock.release()
        if self._log.isEnabledFor(logging.DEBUG) and evt.kind == ZoneStatusUpdated.KIND:
            self._log.debug(
                "Dispatching %s to %d typed subscribers (zone_id=%s changed=%s)",
                evt.kind,
                len(typed_callbacks),
                getattr(evt, "zone_id", None),
                getattr(evt, "changed_fields", None),
            )
        for cb in callbacks:
            try:
                cb(v2_evt)
            except Exception as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
                exc_type = type(exc)
                if exc_type not in self._subscriber_error_types:
                    self._subscriber_error_types.add(exc_type)
                    self._log.warning("Subscriber callback failed: %s", exc_type.__name__)
        for cb in typed_callbacks:
            try:
                cb(evt)
            except Exception as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
                exc_type = type(exc)
                if exc_type not in self._subscriber_error_types:
                    self._subscriber_error_types.add(exc_type)
                    self._log.warning("Subscriber callback failed: %s", exc_type.__name__)

    def _on_kernel_event(self, evt: Event) -> None:
        if self._event_loop is None:
            return
        with contextlib.suppress(RuntimeError):
            self._event_loop.call_soon_threadsafe(self._handle_kernel_event, evt)

    async def async_discover(
        self,
        *,
        timeout_s: float | None = None,
        address: str | None = None,
    ) -> list[DiscoveredPanel]:
        """Discover panels on the network (v2 public API)."""
        timeout = int(timeout_s) if timeout_s is not None else 10
        try:
            result = await E27Kernel.discover(timeout=timeout, address=address)
        except BaseException as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
            self._raise_v2_error(exc, phase="discover")
            raise AssertionError("unreachable") from exc
        panels: list[DiscoveredPanel] = []
        for panel in result.panels:
            panels.append(
                DiscoveredPanel(
                    host=panel.panel_host,
                    port=int(panel.port),
                    tls_port=int(panel.tls_port) if panel.tls_port else None,
                    panel_name=panel.panel_name or None,
                    panel_serial=panel.panel_serial or None,
                    panel_mac=panel.panel_mac or None,
                )
            )
        return panels

    async def async_link(
        self,
        host: str,
        port: int,
        *,
        access_code: str,
        passphrase: str,
        client_identity: Mapping[str, str] | linking_mod.E27Identity | None = None,
        total_timeout_s: float | None = None,
        timeout_s: float | None = None,
    ) -> LinkKeys:
        """Provision link keys for a panel (v2 public API).

        ``total_timeout_s`` bounds connect, discovery nonce, and API_LINK together
        (not per phase). ``None`` uses ``DEFAULT_LINK_TOTAL_TIMEOUT_S`` (15 s).
        """
        if not host:
            raise Elke27InvalidArgument("host must be a non-empty string.")
        if port <= 0:
            raise Elke27InvalidArgument("port must be a positive integer.")
        if not access_code:
            raise Elke27InvalidArgument("access_code must be a non-empty string.")
        if not passphrase:
            raise Elke27InvalidArgument("passphrase must be a non-empty string.")
        if client_identity is None:
            raise Elke27InvalidArgument("client_identity is required for linking.")
        budget = _resolve_link_total_timeout_s(
            total_timeout_s=total_timeout_s,
            timeout_s=timeout_s,
            stacklevel=3,
        )

        self.set_client_identity(client_identity)
        identity = self._v2_client_identity
        assert identity is not None
        panel = {"host": host, "port": port}

        @dataclass(frozen=True)
        class _Credentials:
            access_code: str = dc_field(repr=False)
            passphrase: str = dc_field(repr=False)

        creds = _Credentials(access_code=access_code, passphrase=passphrase)
        deadline = LinkDeadline.from_duration(budget)
        try:
            link_keys = await self._kernel.link(panel, identity, creds, deadline=deadline)
        except Exception as exc:  # noqa: BLE001 -- maps library errors; cancellation and exit pass through
            self._raise_v2_error(exc, phase="link")
            raise AssertionError("unreachable") from exc
        return LinkKeys(
            tempkey_hex=link_keys.tempkey_hex,
            linkkey_hex=link_keys.linkkey_hex,
            linkhmac_hex=link_keys.linkhmac_hex,
        )

    async def async_connect(self, host: str, port: int, link_keys: LinkKeys) -> None:
        """Connect to a panel using link keys (v2 public API)."""
        if not host:
            raise Elke27InvalidArgument("host must be a non-empty string.")
        if port <= 0:
            raise Elke27InvalidArgument("port must be a positive integer.")
        self._reset_bootstrap_state()
        self._prepare_panel_connect_listeners()
        identity = self._v2_client_identity or self._default_identity()
        session_cfg = SessionConfig(host=host, port=port, wire_log=True)
        connect_exc: BaseException | None = None
        max_attempts = 2
        for attempt in range(max_attempts):
            try:
                await self._kernel.connect(
                    self._coerce_link_keys(link_keys),
                    panel={"host": host, "port": port},
                    client_identity=identity,
                    session_config=session_cfg,
                )
                connect_exc = None
                break
            except Exception as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
                connect_exc = exc
                will_retry = attempt + 1 < max_attempts and self._is_retryable_connect_error(exc)
                self._log_connect_attempt_failure(attempt + 1, exc, will_retry=will_retry)
                if not will_retry:
                    break
        if connect_exc is not None:
            self._raise_v2_error(connect_exc, phase="connect")
        if self._connect_failures_warning_logged and not self._connection_lost_logged:
            self._log.info("Panel connection established after connect failures")
        self._connect_failures_warning_logged = False
        self._connected = True
        self._clear_all_entity_stale()
        self._reset_panel_identity_if_new_panel(host, port)
        self._request_panel_version_info()
        if self._snapshot.version == 0:
            self._replace_snapshot(
                panel_info=self._build_panel_info(),
                table_info=self._build_table_info(),
                areas=self._build_area_map(),
                zones=self._build_zone_map(),
                zone_definitions=self._build_zone_definitions(),
                outputs=self._build_output_map(),
                output_definitions=self._build_output_definitions(),
                lights=self._build_light_map(),
                barriers=self._build_barrier_map(),
                locks=self._build_lock_map(),
                thermostats=self._build_thermostat_map(),
            )
        self._maybe_set_ready()

    def _reset_panel_identity_if_new_panel(self, host: str, port: int) -> None:
        """Drop cached serial/MAC/model/firmware when connecting to a different panel.

        Version info is applied patch-style, so a panel that errors or omits fields
        would otherwise inherit the previous panel's identity. Reconnects to the
        same host:port keep it until the new reply arrives.
        """
        key = (host, port)
        if getattr(self, "_identity_panel_key", None) == key:
            return
        self._identity_panel_key = key
        panel = self._kernel.state.panel
        for field in (
            "serial",
            "mac",
            "model",
            "firmware",
            "app_version",
            "application_firmware",
        ):
            setattr(panel, field, None)
        self._replace_snapshot(
            panel_info=self._build_panel_info(),
            areas=self._build_area_map(),
        )

    def _request_panel_version_info(self) -> None:
        """Ask the panel for serial/MAC/model/firmware after HELLO (E1).

        Best effort: the reply fills ``PanelInfo`` via ``PanelVersionInfoUpdated``.
        A send failure, an error reply or missing fields never break connect; the
        fields stay ``None`` and the failure is logged at DEBUG.
        """
        route = ("control", "get_version_info")
        try:
            if self._kernel.requests.get(route) is None:
                self._log.debug(
                    "control.get_version_info not registered; panel identity stays unset"
                )
                return
            # Truly fire-and-forget: expects_reply=False sends directly, with no reply
            # timeout, no retries and no in-flight slot, so later commands are never
            # held behind this optional probe. A reply is still dispatched by route.
            self._kernel.send_request_with_seq(
                self._kernel.next_seq(),
                route[0],
                route[1],
                {},
                pending=True,  # correlate the reply as RESPONSE, not UNSOLICITED
                opaque=None,
                expected_route=route,
                expects_reply=False,
            )
        except Exception as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
            self._log.debug(
                "control.get_version_info request failed; panel identity stays unset: %s",
                type(exc).__name__,
            )

    @property
    def authenticated(self) -> bool:
        """True while the panel has accepted an authenticate in the current session."""
        return self._authenticated

    def _forget_auth_pin(self) -> None:
        self._last_auth_pin = None
        self._auth_pin_session_id = None

    def _remember_auth_pin(self, pin: int) -> None:
        """Cache a PIN only after the panel accepted it."""
        self._last_auth_pin = pin
        self._auth_pin_session_id = self._kernel.state.panel.session_id
        self._authenticated = True

    def _mark_auth_failed(self) -> None:
        self._forget_auth_pin()
        self._authenticated = False
        self._auth_role = None

    def _finish_sync_authenticate_on_loop(
        self,
        auth_epoch: int,
        *,
        success: object,
        error_code: object,
        accepted_pin: int | None,
        seq: int,
    ) -> Result[int]:
        if auth_epoch != self._reauth_epoch:
            return _err(Elke27DisconnectedError("Connection lost during the command."))
        if success is True:
            if accepted_pin is not None:
                self._remember_auth_pin(accepted_pin)
            return _ok(seq)
        self._mark_auth_failed()
        if isinstance(error_code, int):
            return _err(InvalidPin(f"Authenticate failed with error_code={error_code}"))
        return _err(InvalidPin("Authenticate failed with unknown error."))

    def _disconnected_loop_hop_error(self) -> Result[Any]:
        return _err(Elke27DisconnectedError("Connection lost during the command."))

    def _run_on_client_event_loop(
        self, fn: Callable[[], _LoopHopT], *, timeout_s: float
    ) -> _LoopHopT:
        loop = self._event_loop
        if loop is None or not loop.is_running() or self._kernel.current_thread_runs_bound_loop():
            return fn()

        try:
            return run_on_loop(loop, fn, timeout_s=timeout_s)
        except (LoopHopTimeout, LoopHopClosed):
            return cast(_LoopHopT, self._disconnected_loop_hop_error())

    def _cancel_reauth(self) -> bool:
        """Cancel any in-flight re-auth; its outcome is ignored from now on.

        Returns True if a re-auth was still in flight.
        """
        self._reauth_epoch += 1
        inflight = [task for task in self._reauth_tasks if not task.done()]
        for task in inflight:
            task.cancel()
        self._reauth_tasks.clear()
        return bool(inflight)

    def _start_reauth(self, pin: int) -> None:
        """Re-send the cached PIN once after a reconnect (reauth_on_reconnect only)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._log.warning("Re-authentication after reconnect skipped: no running event loop")
            self._mark_auth_failed()
            return
        task = loop.create_task(self._async_reauth_after_reconnect(pin, self._reauth_epoch))
        self._reauth_tasks.add(task)
        task.add_done_callback(self._on_reauth_done)

    def _on_reauth_done(self, task: asyncio.Task[None]) -> None:
        self._reauth_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            # A bug, not a refusal (_async_authenticate turns client errors into a
            # failed Result): surface it with its traceback. The PIN is not logged.
            self._log.error("Re-authentication after reconnect raised", exc_info=exc)

    async def _async_reauth_after_reconnect(self, pin: int, epoch: int) -> None:
        """One authenticate attempt; a refusal, an error reply or no reply is final.

        No reply within the normal request timeout counts as a refusal. On any
        such failure: one WARNING with the error code only (never the PIN), the
        client is marked not authenticated, and the PIN is not sent again. An
        unexpected exception is a bug: the client is marked not authenticated and
        the exception propagates (logged at ERROR by the task's done callback). If
        the client disconnects, closes or the link drops meanwhile (epoch changed),
        the outcome is ignored and the PIN is never restored.
        """
        timeout_s = self._kernel.request_timeout_s
        try:
            result = await asyncio.wait_for(
                self._async_authenticate(pin=pin, timeout_s=timeout_s), timeout=timeout_s
            )
        except TimeoutError:
            result = None
        except BaseException:
            # Cancelled (disconnect/close/link drop bumped the epoch) or a bug: either
            # way the PIN is not re-sent, and a bug still propagates.
            if epoch == self._reauth_epoch:
                self._mark_auth_failed()
            raise
        if epoch != self._reauth_epoch:
            return  # disconnected or closed meanwhile: never restore the PIN
        if result is not None and result.ok:
            self._remember_auth_pin(pin)
            return
        self._mark_auth_failed()
        code = self._last_auth_error_code if result is not None else None
        if code is None:
            self._log.warning(
                "Re-authentication after reconnect got no reply or an error; "
                "treated as refused; not resending"
            )
        else:
            self._log.warning(
                "Re-authentication after reconnect refused (error_code=%d); not resending",
                code,
            )

    def _session_auth_pin(self) -> int | None:
        """The cached PIN if it was accepted in the current session, else None."""
        if self._last_auth_pin is None:
            return None
        if self._auth_pin_session_id != self._kernel.state.panel.session_id:
            self._forget_auth_pin()
            return None
        return self._last_auth_pin

    def _take_reauth_pin(self) -> int | None:
        """PIN to re-send once after a reconnect: None unless reauth_on_reconnect is on."""
        pin = self._last_auth_pin
        # One re-send per cached PIN; a later accepted authenticate caches it again.
        self._forget_auth_pin()
        if not self._reauth_on_reconnect:
            return None
        return pin

    async def async_disconnect(self) -> None:
        """Disconnect the current session (v2 public API)."""
        self._cancel_reauth()
        self._forget_auth_pin()
        self._authenticated = False
        try:
            await self._kernel.close()
        except BaseException as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
            self._raise_v2_error(exc, phase="disconnect")
        self._connected = False
        self._reset_bootstrap_state()
        self._signal_event_stream_end()

    def events(self) -> AsyncIterator[Elke27Event]:
        """Async iterator of v2 events (v2 public API)."""

        async def _iter() -> AsyncIterator[Elke27Event]:
            while True:
                evt = await self._event_queue.get()
                if evt is None:
                    break
                yield evt

        return _iter()

    @property
    def snapshot(self) -> PanelSnapshot:
        """Return the latest immutable snapshot (v2 public API)."""
        return self._snapshot

    def request_link_check(self) -> None:
        """Probe the panel now; disconnect if the probe is not answered.

        Callers can use this when a command times out to get a dead link
        detected within ``keepalive_timeout_s`` instead of waiting for the next
        scheduled keepalive. Safe to call when not connected (no-op).
        """
        self._kernel.request_link_check()

    def get_snapshot(self) -> PanelSnapshot:
        """Return the latest immutable snapshot."""
        return self._snapshot

    def get_area(self, area_id: int) -> V2AreaState | None:
        """Return the latest immutable area snapshot by id."""
        return self._snapshot.areas.get(area_id)

    def get_zone(self, zone_id: int) -> V2ZoneState | None:
        """Return the latest immutable zone snapshot by id."""
        return self._snapshot.zones.get(zone_id)

    def get_csm_snapshot(self) -> CsmSnapshot | None:
        """Return the latest CSM snapshot if available (v2 public API)."""
        return self._kernel.state.csm_snapshot

    async def async_refresh_csm(self) -> CsmSnapshot:
        """
        Refresh CSM data by requesting domain/table snapshots (v2 public API).
        """
        if not self._connected or not self._kernel.state.panel.connected:
            raise Elke27DisconnectedError("Client is not connected.")

        loop = asyncio.get_running_loop()
        done = asyncio.Event()
        arrived: set[int] = set()
        expected: set[int] | None = None

        def _settle() -> None:
            if expected is not None and expected <= arrived:
                done.set()

        def _record(seq: int) -> None:
            arrived.add(seq)
            _settle()

        def _on_response(seq: int, _route: tuple[str, str], _handled: bool) -> None:
            loop.call_soon_threadsafe(_record, seq)

        remove_listener = self._kernel.add_dispatch_listener(_on_response)
        try:
            try:
                expected = set(self._kernel.request_csm_refresh(auth_pin=self._session_auth_pin()))
            except BaseException as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
                self._raise_v2_error(exc, phase="refresh_csm")
            _settle()
            timeout_value = self._kernel.request_timeout_s
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(done.wait(), timeout=timeout_value)
        finally:
            remove_listener()

        snapshot = self._kernel.state.csm_snapshot
        if snapshot is None:
            snapshot = update_csm_snapshot(self._kernel.state) or self._kernel.state.csm_snapshot
        if snapshot is None:
            raise Elke27ProtocolErrorV2("CSM snapshot not available.")
        return snapshot

    async def async_refresh_domain_config(self, domain: str) -> None:
        """
        Refresh domain configuration with paging (v2 public API).
        """
        if not domain.strip():
            raise Elke27InvalidArgument("domain must be a non-empty string.")
        if not self._connected or not self._kernel.state.panel.connected:
            raise Elke27DisconnectedError("Client is not connected.")

        domain_key = domain.strip().lower()
        if domain_key == "area":
            self._refresh_area_config()
        elif domain_key == "zone":
            self._refresh_zone_config()
        elif domain_key == "output":
            self._refresh_output_config()
        elif domain_key == "light":
            self._refresh_light_config()
        elif domain_key == "barrier":
            self._refresh_barrier_config()
        elif domain_key == "lock":
            self._refresh_lock_config()
        elif domain_key == "tstat":
            self._refresh_tstat_config()
        else:
            raise Elke27InvalidArgument(f"Unsupported domain for refresh: {domain}")

    def _refresh_area_config(self) -> None:
        self._safe_request(("area", "get_table_info"))
        self._safe_request(("area", "get_configured"), block_id=1)

    def _refresh_zone_config(self) -> None:
        self._safe_request(("zone", "get_table_info"))
        self._safe_request(("zone", "get_configured"), block_id=1)
        self._safe_request(("zone", "get_defs"), block_id=1)
        if self._kernel.state.inventory.configured_zones:
            for zone_id in sorted(self._kernel.state.inventory.configured_zones):
                self._safe_request(("zone", "get_attribs"), zone_id=zone_id)

    def _refresh_output_config(self) -> None:
        self._safe_request(("output", "get_table_info"))
        self._safe_request(("output", "get_configured"), block_id=1)

    def _refresh_light_config(self) -> None:
        self._safe_request(("light", "get_table_info"))
        self._safe_request(("light", "get_configured"), block_id=1)

    def _refresh_barrier_config(self) -> None:
        self._safe_request(("barrier", "get_table_info"))
        self._safe_request(("barrier", "get_configured"), block_id=1)

    def _refresh_lock_config(self) -> None:
        self._safe_request(("lock", "get_table_info"))
        self._safe_request(("lock", "get_configured"), block_id=1)

    def _refresh_tstat_config(self) -> None:
        self._safe_request(("tstat", "get_table_info"))
        self._safe_request(("tstat", "get_configured"), block_id=1)

    def _safe_request(self, route: RouteKey, /, **kwargs: Any) -> None:
        if self._kernel.requests.get(route) is None:
            return
        try:
            self._kernel.request(route, **kwargs)
        except BaseException as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
            self._raise_v2_error(exc, phase="refresh_domain_config")

    async def async_set_output(self, output_id: int, *, on: bool) -> None:
        """Set an output on or off (v2 public API)."""
        if output_id < 1:
            raise Elke27InvalidArgument("output_id must be a positive integer.")
        if not self._connected or not self._kernel.state.panel.connected:
            raise Elke27DisconnectedError("Client is not connected.")
        status = "ON" if on else "OFF"
        result = await self.async_execute("output_set_status", output_id=output_id, status=status)
        if not result.ok:
            if result.error is not None:
                self._raise_v2_command_error(result.error)
            raise Elke27ProtocolErrorV2("Failed to set output.")

    async def async_set_barrier(self, barrier_id: int, *, open: bool) -> None:
        """Open or close a barrier (v2 public API).

        The command is sent at most once and is never retried: not on a
        transport failure, a panel-busy reply or a missing reply. A missing reply
        raises :class:`Elke27CommandOutcomeUnknownError` because the panel may
        have acted; callers must not resend blindly. Use
        :meth:`async_refresh_barrier` to resync afterwards.
        """
        if not isinstance(barrier_id, int) or isinstance(barrier_id, bool) or barrier_id < 1:
            raise Elke27InvalidArgument("barrier_id must be a positive integer.")
        inv = self._kernel.state.inventory
        if inv.configured_barriers_complete and barrier_id not in inv.configured_barriers:
            raise Elke27InvalidArgument(f"barrier_id {barrier_id} is not configured.")
        if not self._connected or not self._kernel.state.panel.connected:
            raise Elke27DisconnectedError("Client is not connected.")
        status = "open" if open else "close"
        result = await self.async_execute(
            "barrier_set_status", barrier_id=barrier_id, status=status
        )
        if not result.ok:
            if result.error is not None:
                self._raise_v2_command_error(result.error)
            raise Elke27ProtocolErrorV2("Failed to set barrier.")

    async def async_refresh_barrier(self, barrier_id: int) -> V2BarrierState | None:
        """Read one barrier's status (one ``get_status``) and return its state.

        Returns ``None`` when the panel reply did not produce a barrier entry.
        """
        if not isinstance(barrier_id, int) or isinstance(barrier_id, bool) or barrier_id < 1:
            raise Elke27InvalidArgument("barrier_id must be a positive integer.")
        if not self._connected or not self._kernel.state.panel.connected:
            raise Elke27DisconnectedError("Client is not connected.")
        result = await self.async_execute("barrier_get_status", barrier_id=barrier_id)
        if not result.ok:
            if result.error is not None:
                self._raise_v2_command_error(result.error)
            raise Elke27ProtocolErrorV2("Failed to read barrier status.")
        barrier = self._kernel.state.barriers.get(barrier_id)
        if barrier is None:
            return None
        return _v2_barrier_from_state(barrier_id, barrier)

    @overload
    async def async_set_zone_bypass(
        self,
        zone_id: int,
        *,
        bypassed: bool,
        pin: str | int | None = None,
        return_result: Literal[False] = False,
    ) -> None: ...

    @overload
    async def async_set_zone_bypass(
        self,
        zone_id: int,
        *,
        bypassed: bool,
        pin: str | int | None = None,
        return_result: Literal[True],
    ) -> CommandResult: ...

    @overload
    async def async_set_zone_bypass(
        self,
        zone_id: int,
        *,
        bypassed: bool,
        pin: str | int | None = None,
        return_result: bool,
    ) -> CommandResult | None: ...

    async def async_set_zone_bypass(
        self,
        zone_id: int,
        *,
        bypassed: bool,
        pin: str | int | None = None,
        return_result: bool = False,
    ) -> CommandResult | None:
        """Set a zone bypass state (v2 public API).

        ``pin`` is a digit string (leading zeros allowed) or a positive int; it is
        sent as a JSON integer.

        With ``return_result=True`` a :class:`CommandResult` carrying the
        post-command status-refresh outcome is returned; the default stays
        ``None`` for backward compatibility.
        """
        if zone_id < 1:
            raise Elke27InvalidArgument("zone_id must be a positive integer.")
        if pin is None or pin == "":
            raise Elke27PinRequiredError("PIN is required to bypass zones.")
        # zone.set_status takes the PIN as a JSON integer, like area.set_arm_state;
        # a string PIN is answered with 11008 (not authorized).
        pin_value = _normalize_area_pin(pin, action="bypass zones")
        result = await self.async_execute(
            "zone_set_status",
            zone_id=zone_id,
            pin=pin_value,
            bypassed=bypassed,
            timeout_s=15.0,
        )
        if not result.ok:
            if result.error is not None:
                self._raise_v2_command_error(result.error)
            raise Elke27ProtocolErrorV2("Failed to set zone bypass.")
        if return_result:
            return CommandResult(
                route="zone_set_status", status_refresh_ok=result.status_refresh_ok
            )
        return None

    def _raise_if_night_arm_ignored(self, area_id: int) -> None:
        after = self.snapshot.areas.get(area_id)
        if after is None:
            raise Elke27CommandOutcomeUnknownError(
                ("area", "set_arm_state"),
                "The panel acknowledged area.set_arm_state but the area is missing from "
                "the snapshot after refresh; the resulting arm state is unknown.",
            )
        if after.arm_mode is ArmMode.ARMED_NIGHT:
            return
        if (
            after.arm_mode is ArmMode.DISARMED
            and after.arming
            and after.arm_cmd_mode is ArmMode.ARMED_NIGHT
        ):
            return
        raise Elke27StayInstantRequiredError()

    @overload
    async def async_arm_area(
        self,
        area_id: int,
        *,
        mode: ArmMode,
        pin: str | int | None = None,
        auto_stay_cancel: bool = False,
        exit_delay_cancel: bool = False,
        return_result: Literal[False] = False,
    ) -> None: ...

    @overload
    async def async_arm_area(
        self,
        area_id: int,
        *,
        mode: ArmMode,
        pin: str | int | None = None,
        auto_stay_cancel: bool = False,
        exit_delay_cancel: bool = False,
        return_result: Literal[True],
    ) -> CommandResult: ...

    @overload
    async def async_arm_area(
        self,
        area_id: int,
        *,
        mode: ArmMode,
        pin: str | int | None = None,
        auto_stay_cancel: bool = False,
        exit_delay_cancel: bool = False,
        return_result: bool,
    ) -> CommandResult | None: ...

    async def async_arm_area(
        self,
        area_id: int,
        *,
        mode: ArmMode,
        pin: str | int | None = None,
        auto_stay_cancel: bool = False,
        exit_delay_cancel: bool = False,
        return_result: bool = False,
    ) -> CommandResult | None:
        """Arm an area using the requested mode (v2 public API).

        ``pin`` is a digit string (leading zeros allowed) or a positive int.

        With ``return_result=True`` a :class:`CommandResult` carrying the
        post-command status-refresh outcome is returned; the default stays
        ``None`` for backward compatibility.
        """
        if area_id < 1:
            raise Elke27InvalidArgument("area_id must be a positive integer.")
        if mode is ArmMode.DISARMED:
            return await self.async_disarm_area(
                area_id,
                pin=_normalize_area_pin(pin, action="disarm"),
                auto_stay_cancel=auto_stay_cancel,
                exit_delay_cancel=exit_delay_cancel,
                return_result=return_result,
            )
        if mode not in _BASE_SUPPORTED_ARM_MODES and mode is not ArmMode.ARMED_NIGHT:
            raise Elke27InvalidArgument(
                f"The E27 panel does not support arm mode {mode.value!r}; "
                "use armed_away, armed_stay, or armed_night."
            )
        if mode is ArmMode.ARMED_NIGHT:
            app_version = self._kernel.state.panel.app_version
            app_tuple = application_firmware_tuple_from_app_field(app_version)
            if app_tuple is None:
                raise Elke27PanelApplicationFirmwareUnknownError(
                    "Panel application firmware version is unknown."
                )
            if not version_tuple_at_least(app_tuple, NIGHT_ARM_MIN_FIRMWARE):
                raise Elke27NightArmFirmwareTooOldError(
                    "Arm night requires panel application firmware 0.0.5.37 or later.",
                    required=NIGHT_ARM_MIN_FIRMWARE,
                    actual=app_tuple,
                )
        pin_value = _normalize_area_pin(pin, action="arm")
        arm_state = _panel_arm_state_for_mode(mode)
        result = await self.async_execute(
            "area_set_arm_state",
            area_id=area_id,
            arm_state=arm_state,
            pin=pin_value,
            auto_stay_cancel=auto_stay_cancel,
            exit_delay_cancel=exit_delay_cancel,
        )
        if not result.ok:
            if result.error is not None:
                self._raise_v2_command_error(result.error)
            raise Elke27ProtocolErrorV2("Failed to arm area.")
        if mode is ArmMode.ARMED_NIGHT:
            if result.status_refresh_ok is False:
                raise Elke27CommandOutcomeUnknownError(
                    ("area", "set_arm_state"),
                    "The panel acknowledged area.set_arm_state but the status "
                    "could not be confirmed; the resulting arm state is unknown.",
                )
            self._raise_if_night_arm_ignored(area_id)
        if return_result:
            return CommandResult(
                route="area_set_arm_state", status_refresh_ok=result.status_refresh_ok
            )
        return None

    @overload
    async def async_disarm_area(
        self,
        area_id: int,
        *,
        pin: str | int,
        auto_stay_cancel: bool = False,
        exit_delay_cancel: bool = False,
        return_result: Literal[False] = False,
    ) -> None: ...

    @overload
    async def async_disarm_area(
        self,
        area_id: int,
        *,
        pin: str | int,
        auto_stay_cancel: bool = False,
        exit_delay_cancel: bool = False,
        return_result: Literal[True],
    ) -> CommandResult: ...

    @overload
    async def async_disarm_area(
        self,
        area_id: int,
        *,
        pin: str | int,
        auto_stay_cancel: bool = False,
        exit_delay_cancel: bool = False,
        return_result: bool,
    ) -> CommandResult | None: ...

    async def async_disarm_area(
        self,
        area_id: int,
        *,
        pin: str | int,
        auto_stay_cancel: bool = False,
        exit_delay_cancel: bool = False,
        return_result: bool = False,
    ) -> CommandResult | None:
        """Disarm an area (v2 public API).

        ``pin`` is a digit string (leading zeros allowed) or a positive int.

        With ``return_result=True`` a :class:`CommandResult` carrying the
        post-command status-refresh outcome is returned; the default stays
        ``None`` for backward compatibility.
        """
        if area_id < 1:
            raise Elke27InvalidArgument("area_id must be a positive integer.")
        pin_value = _normalize_area_pin(pin, action="disarm")
        result = await self.async_execute(
            "area_set_arm_state",
            area_id=area_id,
            arm_state="DISARMED",
            pin=pin_value,
            auto_stay_cancel=auto_stay_cancel,
            exit_delay_cancel=exit_delay_cancel,
        )
        if not result.ok:
            if result.error is not None:
                self._raise_v2_command_error(result.error)
            raise Elke27ProtocolErrorV2("Failed to disarm area.")
        if return_result:
            return CommandResult(
                route="area_set_arm_state", status_refresh_ok=result.status_refresh_ok
            )
        return None

    async def discover(
        self,
        *,
        timeout: int = 10,  # noqa: ASYNC109 -- public keyword timeout stays stable
        address: str | None = None,
    ) -> Result[DiscoverResult]:
        try:
            panels: DiscoverResult = await E27Kernel.discover(timeout=timeout, address=address)
            return Result(ok=True, data=panels, error=None)
        except _CLIENT_EXCEPTIONS as exc:
            return Result(ok=False, data=None, error=self._normalize_error(exc, phase="discover"))

    async def link(
        self,
        panel: discovery_mod.E27System | dict[str, Any],
        client_identity: E27Identity,
        credentials: Any,
        *,
        total_timeout_s: float | None = None,
        timeout_s: float | None = None,
    ) -> Result[Any]:
        try:
            budget = _resolve_link_total_timeout_s(
                total_timeout_s=total_timeout_s,
                timeout_s=timeout_s,
                stacklevel=3,
            )
            keys: E27LinkKeys = await self._kernel.link(
                panel,
                client_identity,
                credentials,
                deadline=LinkDeadline.from_duration(budget),
            )
            return Result(ok=True, data=keys, error=None)
        except _CLIENT_EXCEPTIONS as exc:
            return Result(ok=False, data=None, error=self._normalize_error(exc, phase="link"))

    async def connect(
        self,
        link_keys: Any,
        *,
        panel: discovery_mod.E27System | dict[str, Any] | None = None,
        client_identity: E27Identity | None = None,
        session_config: SessionConfig | None = None,
    ) -> Result[None]:
        try:
            self._prepare_panel_connect_listeners()
            await asyncio.to_thread(self._kernel.load_features_blocking, self._feature_modules)
            await self._kernel.connect(
                link_keys,
                panel=panel,
                client_identity=client_identity,
                session_config=session_config,
            )
            self._connected = True
            return _ok(None)
        except _CLIENT_EXCEPTIONS as exc:
            return _err(self._normalize_error(exc, phase="connect"))

    async def close(self) -> Result[None]:
        self._cancel_reauth()
        self._forget_auth_pin()
        self._authenticated = False
        self._connected = False
        try:
            await self._kernel.close()
            return _ok(None)
        except _CLIENT_EXCEPTIONS as exc:
            return _err(self._normalize_error(exc, phase="close"))

    async def disconnect(self) -> Result[None]:
        return await self.close()

    def request(
        self,
        route: RouteKey,
        /,
        *,
        pending: bool = True,
        opaque: Any = None,
        **kwargs: Any,
    ) -> Result[int]:
        if route == ("control", "authenticate"):
            return self._request_authenticate(route, pending=pending, opaque=opaque, **kwargs)
        try:
            seq: int = self._kernel.request(route, pending=pending, opaque=opaque, **kwargs)
            return _ok(seq)
        except _CLIENT_EXCEPTIONS as exc:
            detail = f"route={route[0]}.{route[1]}"
            return _err(self._normalize_error(exc, phase="request", detail=detail))

    async def async_execute(
        self,
        command_key: str,
        /,
        *,
        timeout_s: float | None = None,
        **params: Any,
    ) -> Result[Mapping[str, Any]]:
        area_id = params.get("area_id") if command_key == "area_set_arm_state" else None
        if not isinstance(area_id, int) or area_id < 1:
            return await self._async_execute_impl(command_key, timeout_s=timeout_s, **params)
        # Track the #29 arm write path (write, refresh, publication wait) per area.
        self._arm_write_inflight_area_ids[area_id] += 1
        try:
            return await self._async_execute_impl(command_key, timeout_s=timeout_s, **params)
        finally:
            self._arm_write_inflight_area_ids[area_id] -= 1
            if self._arm_write_inflight_area_ids[area_id] <= 0:
                del self._arm_write_inflight_area_ids[area_id]

    async def async_raw_request(
        self,
        message: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
        allow_installer: bool = False,
    ) -> Result[Mapping[str, Any]]:
        """Send one raw E27 API message over the current session (decision 34).

        ``message`` is the inner API dict, exactly one domain with exactly one
        verb, e.g. ``{"net_dev": {"get_list": {...}}}``, without ``seq`` or
        ``session_id`` (the library owns both). The reply is correlated by seq and
        returned with ``seq``/``session_id`` removed.

        The verb's value is sent unchanged and may be any JSON value: an object,
        a list, a string, a finite number, a bool or ``None`` (e.g.
        ``{"net_dev": {"get_list": 1}}``). Anything else (bytes, sets, tuples,
        NaN/Infinity, other objects) raises ``Elke27InvalidArgument`` before
        sending. Permission depends only on the (domain, verb) pair, never on
        the value's shape.

        Raw replies do not update library state: they are returned to the
        caller only and are never dispatched to the feature handlers (so the
        snapshot, inventory and events do not see them). Re-read through the
        normal API if state must reflect a raw write.

        Unknown routes (not in elke27's permission table) are sent as opaque
        installer-level messages: the library cannot check what they do, whether
        they need the panel disarmed, or whether they are safe to repeat. The
        caller owns the safety of every unknown route. Raw requests, ``get_*``
        verbs included, are never resent: a sent request whose reply is lost
        comes back with ``Elke27CommandOutcomeUnknownError`` as its ``error``.

        Not part of the Home Assistant contract: the client must be constructed
        with ``enable_raw_passthrough=True``. Messages whose route needs more than
        encryption-key permission, or whose route is unknown, are refused before
        sending unless ``allow_installer=True``. This method never authenticates;
        elevate first with ``async_execute("control_authenticate", pin=...)``.

        Message and reply bodies are never logged at any level, including inbound
        and outbound debug lines. Only the one-line summary records the route,
        outcome, panel error code, elapsed time and the ``allow_installer`` flag. A sent
        message with no reply is reported as ``Elke27CommandOutcomeUnknownError``;
        re-read state instead of retrying.
        """
        started = time.monotonic()
        route_label = "?"
        outcome = "error"
        error_code: int | None = None
        try:
            if not self._raw_passthrough_enabled:
                raise Elke27PermissionError(
                    "Raw pass-through is disabled; construct the client with "
                    "enable_raw_passthrough=True."
                )
            domain, verb, payload = _split_raw_message(message)
            route_label = f"{domain}.{verb}"
            level = _raw_route_permission(domain, verb)
            installer_level = level is None or level not in (
                PermissionLevel.PLT_ENCRYPTION_KEY,
                PermissionLevel.PLT_ENCRYPTION_KEY_DISARMED,
            )
            if installer_level and not allow_installer:
                raise Elke27PermissionError(
                    f"Raw {route_label} needs allow_installer=True (installer-level or unknown route)."
                )
            if self._kernel.state.panel.session_id is None:
                return _err(NotAuthenticatedError(f"raw {route_label}: missing session."))
            if level is not None and requires_disarmed(level) and not self._all_areas_disarmed():
                raise Elke27PermissionError("This action requires all areas to be disarmed.")
            result = await self._async_raw_send(
                domain, verb, payload, route=(domain, verb), timeout_s=timeout_s
            )
            if result.ok and result.data is not None:
                error_code = self._extract_error_code(result.data, (domain, verb))
                if error_code is not None:
                    reason = panel_error_reason(error_code)
                    return _err(panel_error_from_code(error_code, reason))
                outcome = "ok"
            elif result.error is not None:
                outcome = type(result.error).__name__
            return result
        except (Elke27PermissionError, Elke27InvalidArgument) as exc:
            outcome = type(exc).__name__
            return _err(exc)
        finally:
            # One line, never contents: route, outcome, code, timing, opt-in flag.
            self._log.info(
                "Raw pass-through route=%s outcome=%s error_code=%s elapsed_ms=%d allow_installer=%s",
                route_label,
                outcome,
                error_code,
                int((time.monotonic() - started) * 1000),
                allow_installer,
            )

    async def _async_raw_send(
        self,
        domain: str,
        verb: str,
        payload: JsonValue,
        *,
        route: RouteKey,
        timeout_s: float | None,
    ) -> Result[Mapping[str, Any]]:
        timeout_value = timeout_s if timeout_s is not None else self._kernel.request_timeout_s
        seq = self._kernel.next_seq()
        # Marked before sending and never evicted while in flight; after the wait
        # it stays marked in a bounded late-reply window (logs, handlers, retries).
        self._kernel.mark_raw_passthrough(seq)
        try:
            return await self._async_raw_send_marked(
                seq, domain, verb, payload, route=route, timeout_value=timeout_value
            )
        finally:
            self._kernel.finish_raw_passthrough(seq)

    async def _async_raw_send_marked(
        self,
        seq: int,
        domain: str,
        verb: str,
        payload: JsonValue,
        *,
        route: RouteKey,
        timeout_value: float,
    ) -> Result[Mapping[str, Any]]:
        label = f"raw:{domain}.{verb}"
        loop = asyncio.get_running_loop()
        future = self._kernel.pending_responses.create(
            seq, command_key=label, expected_route=route, loop=loop
        )
        sent_event = asyncio.Event()
        self._kernel.register_sent_event(seq, sent_event)
        try:
            self._send_tracked_request(
                future,
                seq,
                domain,
                verb,
                payload,
                pending=False,
                opaque=None,
                expected_route=route,
                timeout_s=timeout_value,
            )
        except _CLIENT_EXCEPTIONS as exc:
            return _err(self._normalize_error(exc, phase="execute", detail=f"{label} seq={seq}"))
        # Raw messages are opaque, so any sent-but-unanswered one is outcome-unknown.
        wait_result = await self._await_kernel_command_response(
            seq=seq,
            command_key=label,
            sent_event=sent_event,
            future=future,
            per_attempt_timeout_s=timeout_value,
            route=route,
        )
        if not wait_result.ok:
            return wait_result
        msg = wait_result.data
        if msg is None or not self._has_expected_payload(msg, route):
            return _err(ProtocolError(f"{label} reply missing its payload."))
        reply = {k: v for k, v in msg.items() if k not in ("seq", "session_id")}
        return _ok(reply)

    async def _async_execute_impl(
        self,
        command_key: str,
        /,
        *,
        timeout_s: float | None = None,
        **params: Any,
    ) -> Result[Mapping[str, Any]]:
        if command_key == "control_authenticate":
            try:
                permission_level = permission_for_generator(command_key)
            except Elke27ProtocolErrorV2 as exc:
                return _err(exc)

            permission_error = self._enforce_permissions(command_key, permission_level)
            if permission_error is not None:
                return _err(permission_error)

            pin_value = params.get("pin")
            if pin_value is None or (isinstance(pin_value, str) and not pin_value):
                return _err(Elke27PinRequiredError())
            # Bad PINs are caller errors, rejected before anything is sent, the
            # same as the other PIN paths (Elke27InvalidArgument, not InvalidPinError).
            if isinstance(pin_value, str):
                if not is_ascii_digit_string(pin_value):
                    return _err(Elke27InvalidArgument("PIN must be a non-empty digit string."))
                # The authenticate "pin" is a JSON number (Dealer API: {"pin":3456}), so a
                # leading zero cannot be sent. Refuse rather than silently drop it.
                if len(pin_value) > 1 and pin_value.startswith("0"):
                    return _err(
                        Elke27InvalidArgument(
                            "PIN has a leading zero; the panel's authenticate pin is numeric "
                            "and cannot carry it."
                        )
                    )
                pin_int = int(pin_value)
            elif isinstance(pin_value, int) and not isinstance(pin_value, bool):
                if pin_value <= 0:
                    return _err(Elke27InvalidArgument("PIN must be a positive integer."))
                pin_int = pin_value
            else:
                return _err(Elke27InvalidArgument("PIN must be a non-empty digit string."))

            auth_epoch = self._reauth_epoch
            auth_result = await self._async_authenticate(pin=pin_int, timeout_s=timeout_s)
            if auth_epoch != self._reauth_epoch:
                return _err(Elke27DisconnectedError("Connection lost during the command."))
            if auth_result.ok:
                self._remember_auth_pin(pin_int)
            else:
                self._mark_auth_failed()
            return auth_result

        spec = COMMANDS.get(command_key)
        if spec is None:
            return _err(ProtocolError(f"Unknown command_key={command_key!r}"))

        canonical_key = canonical_generator_key(spec.generator.__name__)
        try:
            permission_level = permission_for_generator(canonical_key)
        except Elke27ProtocolErrorV2 as exc:
            return _err(exc)

        permission_error = self._enforce_permissions(command_key, permission_level)
        if permission_error is not None:
            return _err(permission_error)

        if requires_disarmed(permission_level) and not self._all_areas_disarmed():
            return _err(Elke27PermissionError("This action requires all areas to be disarmed."))

        if requires_pin(permission_level):
            pin_value = params.get("pin")
            if pin_value is None or (isinstance(pin_value, str) and not pin_value):
                return _err(Elke27PinRequiredError())
            if isinstance(pin_value, str):
                if not is_ascii_digit_string(pin_value):
                    return _err(Elke27InvalidArgument("PIN must be a non-empty digit string."))
            elif isinstance(pin_value, int):
                if pin_value <= 0:
                    return _err(Elke27InvalidArgument("PIN must be a positive integer."))
            else:
                return _err(Elke27InvalidArgument("PIN must be a non-empty digit string."))

        if spec.response_mode == "single":
            if spec.key == "area_get_attribs":
                configured = self._kernel.state.inventory.configured_areas
                if not configured:
                    configured_result = await self.async_execute("area_get_configured")
                    if not configured_result.ok:
                        return _err(
                            configured_result.error or ProtocolError("area_get_configured failed.")
                        )
            if spec.key == "zone_get_attribs":
                configured = self._kernel.state.inventory.configured_zones
                if not configured:
                    configured_result = await self.async_execute("zone_get_configured")
                    if not configured_result.ok:
                        return _err(
                            configured_result.error or ProtocolError("zone_get_configured failed.")
                        )
            if spec.key == "output_get_attribs":
                inv = self._kernel.state.inventory
                if not inv.configured_outputs and not inv.configured_outputs_complete:
                    configured_result = await self.async_execute("output_get_configured")
                    if not configured_result.ok:
                        return _err(
                            configured_result.error
                            or ProtocolError("output_get_configured failed.")
                        )
                    outputs = (
                        configured_result.data.get("outputs") if configured_result.data else None
                    )
                    if isinstance(outputs, list):
                        outputs_list = cast(list[object], outputs)
                        inv.configured_outputs = {
                            item for item in outputs_list if isinstance(item, int) and item >= 1
                        }
                    inv.configured_outputs_complete = True
            if spec.key == "light_get_attribs":
                inv = self._kernel.state.inventory
                if not inv.configured_lights and not inv.configured_lights_complete:
                    configured_result = await self.async_execute("light_get_configured")
                    if not configured_result.ok:
                        return _err(
                            configured_result.error or ProtocolError("light_get_configured failed.")
                        )
                    lights = (
                        configured_result.data.get("lights") if configured_result.data else None
                    )
                    if isinstance(lights, list):
                        lights_list = cast(list[object], lights)
                        inv.configured_lights = {
                            item for item in lights_list if isinstance(item, int) and item >= 1
                        }
                    inv.configured_lights_complete = True
            if spec.key == "barrier_get_attribs":
                inv = self._kernel.state.inventory
                if not inv.configured_barriers and not inv.configured_barriers_complete:
                    configured_result = await self.async_execute("barrier_get_configured")
                    if not configured_result.ok:
                        return _err(
                            configured_result.error
                            or ProtocolError("barrier_get_configured failed.")
                        )
                    barriers = (
                        configured_result.data.get("barriers") if configured_result.data else None
                    )
                    if isinstance(barriers, list):
                        barriers_list = cast(list[object], barriers)
                        inv.configured_barriers = {
                            item for item in barriers_list if isinstance(item, int) and item >= 1
                        }
                    inv.configured_barriers_complete = True
            if spec.key == "lock_get_attribs":
                inv = self._kernel.state.inventory
                if not inv.configured_locks and not inv.configured_locks_complete:
                    configured_result = await self.async_execute("lock_get_configured")
                    if not configured_result.ok:
                        return _err(
                            configured_result.error or ProtocolError("lock_get_configured failed.")
                        )
                    locks = configured_result.data.get("locks") if configured_result.data else None
                    if isinstance(locks, list):
                        locks_list = cast(list[object], locks)
                        inv.configured_locks = {
                            item for item in locks_list if isinstance(item, int) and item >= 1
                        }
                    inv.configured_locks_complete = True
            if spec.key == "tstat_get_attribs":
                inv = self._kernel.state.inventory
                if not inv.configured_tstats and not inv.configured_tstats_complete:
                    configured_result = await self.async_execute("tstat_get_configured")
                    if not configured_result.ok:
                        return _err(
                            configured_result.error or ProtocolError("tstat_get_configured failed.")
                        )
                    tstats = (
                        configured_result.data.get("tstats") if configured_result.data else None
                    )
                    if isinstance(tstats, list):
                        tstats_list = cast(list[object], tstats)
                        inv.configured_tstats = {
                            item for item in tstats_list if isinstance(item, int) and item >= 1
                        }
                    inv.configured_tstats_complete = True
            if spec.key == "user_get_attribs":
                inv = self._kernel.state.inventory
                if not inv.configured_users and not inv.configured_users_complete:
                    configured_result = await self.async_execute("user_get_configured")
                    if not configured_result.ok:
                        return _err(
                            configured_result.error or ProtocolError("user_get_configured failed.")
                        )
                    users = configured_result.data.get("users") if configured_result.data else None
                    if isinstance(users, list):
                        users_list = cast(list[object], users)
                        inv.configured_users = {
                            item for item in users_list if isinstance(item, int) and item >= 1
                        }
                    inv.configured_users_complete = True
            if spec.key == "keypad_get_attribs":
                inv = self._kernel.state.inventory
                if not inv.configured_keypads and not inv.configured_keypads_complete:
                    configured_result = await self.async_execute("keypad_get_configured")
                    if not configured_result.ok:
                        return _err(
                            configured_result.error
                            or ProtocolError("keypad_get_configured failed.")
                        )
                    keypads = (
                        configured_result.data.get("keypads") if configured_result.data else None
                    )
                    if isinstance(keypads, list):
                        keypads_list = cast(list[object], keypads)
                        inv.configured_keypads = {
                            item for item in keypads_list if isinstance(item, int) and item >= 1
                        }
                    inv.configured_keypads_complete = True
            pin_error = self._wire_pin_string_error(spec, params)
            if pin_error is not None:
                return _err(pin_error)

            if spec.key == "zone_set_status":
                zone_id = params.get("zone_id")
                if isinstance(zone_id, int) and zone_id > 0:
                    self._record_local_zone_bypass(zone_id)

            skip_busy_backoff = (
                spec.key == "area_set_arm_state" and params.get("arm_state") == "DISARMED"
            )
            panel_busy_attempt = 0
            timeout_value = timeout_s if timeout_s is not None else self._kernel.request_timeout_s
            while True:
                params_for_generator = self._coerce_pin_for_generator(spec, params)
                try:
                    payload, expected_route = spec.generator(**params_for_generator)
                except NotImplementedError as exc:
                    return _err(exc)
                except _CLIENT_EXCEPTIONS as exc:
                    detail = f"command_key={command_key}"
                    return _err(self._normalize_error(exc, phase="execute", detail=detail))

                loop = asyncio.get_running_loop()
                # Deadline for this attempt's full transport budget; the post-write
                # refresh and publication wait only get what is left (PR #29 Bugbot).
                command_deadline = loop.time() + self._command_transport_wait_budget_s(
                    timeout_value
                )
                seq = self._kernel.next_seq()
                future = self._kernel.pending_responses.create(
                    seq,
                    command_key=command_key,
                    expected_route=expected_route,
                    loop=loop,
                )
                sent_event = asyncio.Event()
                self._kernel.register_sent_event(seq, sent_event)

                publication_owner: int | None = None
                try:
                    if command_key in self._REPLY_PUBLICATION_COMMANDS:
                        self._begin_reply_publication_command(seq, expected_route, loop)
                        publication_owner = seq

                    try:
                        self._send_tracked_request(
                            future,
                            seq,
                            spec.domain,
                            spec.command,
                            payload,
                            pending=False,
                            opaque=None,
                            expected_route=expected_route,
                            timeout_s=timeout_value,
                        )
                    except _CLIENT_EXCEPTIONS as exc:
                        detail = f"command_key={command_key} seq={seq}"
                        return _err(self._normalize_error(exc, phase="execute", detail=detail))

                    wait_result = await self._await_kernel_command_response(
                        seq=seq,
                        command_key=command_key,
                        sent_event=sent_event,
                        future=future,
                        per_attempt_timeout_s=timeout_value,
                        route=None
                        if is_read_only_route(spec.domain, spec.command)
                        else (spec.domain, spec.command),
                    )
                    if not wait_result.ok:
                        return wait_result
                    msg = wait_result.data
                    if msg is None:
                        return _err(ProtocolError(f"{command_key} returned no response payload."))

                    if not self._has_expected_payload(msg, expected_route):
                        return _err(
                            ProtocolError(
                                f"{command_key} missing response payload for {expected_route[0]}.{expected_route[1]}"
                            )
                        )

                    error_code = self._extract_error_code(msg, expected_route)
                    if error_code is not None:
                        if (
                            self._is_panel_busy_error_code(error_code)
                            and command_key not in _SEND_ONCE_COMMANDS
                            and panel_busy_attempt < self._request_max_transport_retries()
                        ):
                            panel_busy_attempt += 1
                            if self._log.isEnabledFor(logging.DEBUG):
                                self._log.debug(
                                    "Panel busy (11039) on %s; retry %s/%s",
                                    command_key,
                                    panel_busy_attempt,
                                    self._request_max_transport_retries(),
                                )
                            await self._sleep_transport_backoff(
                                panel_busy_attempt, skip_for_disarm=skip_busy_backoff
                            )
                            continue
                        return _err(
                            self._panel_error_for_async_execute(
                                command_key,
                                error_code,
                                user_code_sent=self._payload_carried_user_code(payload),
                            )
                        )

                    response_payload = self._extract_response_payload(msg, expected_route)
                    status_refresh_ok = await self._status_refresh_after_successful_write(
                        command_key,
                        params,
                        response_payload,
                        timeout_s=command_deadline - loop.time(),
                    )
                    if self._command_needs_reply_publication_wait(command_key, response_payload):
                        try:
                            published = await self._await_reply_snapshot_publication(
                                seq, deadline=command_deadline
                            )
                        except (
                            Elke27DisconnectedError,
                            Elke27SnapshotPublicationError,
                        ) as publication_failed:
                            return _err(publication_failed)
                        if not published:
                            if command_key not in {"area_set_arm_state", "zone_set_status"}:
                                return _err(
                                    Elke27SnapshotPublicationError(
                                        "Timed out waiting for snapshot publication."
                                    )
                                )
                            self._mark_write_target_stale(command_key, params)
                            status_refresh_ok = False
                    return _ok(response_payload, status_refresh_ok=status_refresh_ok)
                finally:
                    if publication_owner is not None:
                        self._release_reply_publication_command(publication_owner)

        if spec.response_mode != "paged_blocks":
            return _err(ProtocolError(f"Command {command_key!r} has unsupported response_mode."))

        if spec.block_field is None or spec.block_count_field is None:
            return _err(ProtocolError(f"Command {command_key!r} is missing paging metadata."))

        merge_fn = self._resolve_merge_strategy(spec.merge_strategy)
        if merge_fn is None:
            return _err(ProtocolError(f"Command {command_key!r} is missing merge_strategy."))

        timeout_value = timeout_s if timeout_s is not None else self._kernel.request_timeout_s
        pin_error = self._wire_pin_string_error(spec, params)
        if pin_error is not None:
            return _err(pin_error)

        block_id = spec.first_block
        block_count: int | None = None
        blocks: list[PagedBlock] = []

        while True:
            panel_busy_attempt = 0
            response_payload: Mapping[str, Any] | None = None
            while True:
                params_with_block = dict(params)
                params_with_block[spec.block_field] = block_id
                params_for_generator = self._coerce_pin_for_generator(spec, params_with_block)

                try:
                    payload, expected_route = spec.generator(**params_for_generator)
                except NotImplementedError as exc:
                    return _err(exc)
                except _CLIENT_EXCEPTIONS as exc:
                    detail = f"command_key={command_key}"
                    return _err(self._normalize_error(exc, phase="execute", detail=detail))

                loop = asyncio.get_running_loop()
                seq = self._kernel.next_seq()
                future = self._kernel.pending_responses.create(
                    seq,
                    command_key=command_key,
                    expected_route=expected_route,
                    loop=loop,
                )
                sent_event = asyncio.Event()
                self._kernel.register_sent_event(seq, sent_event)
                try:
                    self._send_tracked_request(
                        future,
                        seq,
                        spec.domain,
                        spec.command,
                        payload,
                        pending=False,
                        opaque=None,
                        expected_route=expected_route,
                        timeout_s=timeout_value,
                    )
                except _CLIENT_EXCEPTIONS as exc:
                    detail = f"command_key={command_key} seq={seq}"
                    return _err(self._normalize_error(exc, phase="execute", detail=detail))

                wait_result = await self._await_kernel_command_response(
                    seq=seq,
                    command_key=command_key,
                    sent_event=sent_event,
                    future=future,
                    per_attempt_timeout_s=timeout_value,
                )
                if not wait_result.ok:
                    return wait_result
                msg = wait_result.data
                if msg is None:
                    return _err(ProtocolError(f"{command_key} returned no response payload."))

                if not self._has_expected_payload(msg, expected_route):
                    return _err(
                        ProtocolError(
                            f"{command_key} missing response payload for {expected_route[0]}.{expected_route[1]}"
                        )
                    )

                error_code = self._extract_error_code(msg, expected_route)
                if error_code is not None:
                    if (
                        self._is_panel_busy_error_code(error_code)
                        and panel_busy_attempt < self._request_max_transport_retries()
                    ):
                        panel_busy_attempt += 1
                        if self._log.isEnabledFor(logging.DEBUG):
                            self._log.debug(
                                "Panel busy (11039) on %s block=%s; retry %s/%s",
                                command_key,
                                block_id,
                                panel_busy_attempt,
                                self._request_max_transport_retries(),
                            )
                        await self._sleep_transport_backoff(panel_busy_attempt)
                        continue
                    return _err(
                        self._panel_error_for_async_execute(
                            command_key,
                            error_code,
                            user_code_sent=self._payload_carried_user_code(payload),
                        )
                    )

                response_payload = self._extract_response_payload(msg, expected_route)
                break

            if response_payload is None:
                return _err(ProtocolError(f"{command_key} missing block response payload."))
            response_block_count = self._coerce_block_count(
                response_payload.get(spec.block_count_field)
            )
            if block_count is None:
                block_count = response_block_count
                if block_count is None:
                    return _err(ProtocolError(f"{command_key} missing block_count in response."))
                if block_count > MAX_PAGED_BLOCK_COUNT:
                    return _err(
                        ProtocolError(
                            f"{command_key} block_count {block_count} exceeds the limit "
                            f"of {MAX_PAGED_BLOCK_COUNT}."
                        )
                    )
            elif response_block_count is not None and response_block_count != block_count:
                return _err(ProtocolError(f"{command_key} block_count mismatch in response."))

            blocks.append(PagedBlock(block_id=block_id, payload=response_payload))

            if block_id >= block_count:
                break
            block_id += 1

        try:
            merged_payload = cast(Mapping[str, Any], merge_fn(blocks, block_count or len(blocks)))
        except Exception as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
            return _err(ProtocolError(f"{command_key} merge failed: {exc}"))

        return _ok(merged_payload)

    def _request_authenticate(
        self,
        route: RouteKey,
        /,
        *,
        pending: bool = True,
        opaque: Any = None,
        **kwargs: Any,
    ) -> Result[int]:
        if opaque is None:
            auth_waiter: Any = concurrent.futures.Future[dict[str, object]]()
        else:
            auth_waiter = opaque
        if not (hasattr(auth_waiter, "result") or hasattr(auth_waiter, "get")):
            return _err(ProtocolError("Authenticate opaque must support result() or get()."))
        if self._kernel.current_thread_runs_bound_loop():
            return _err(
                ProtocolError(
                    "Synchronous authenticate cannot run on the asyncio event-loop thread; "
                    'use async_execute("control_authenticate", ...) instead.'
                )
            )
        pin_value = kwargs.get("pin")
        accepted_pin: int | None = None
        if isinstance(pin_value, str) and is_ascii_digit_string(pin_value):
            accepted_pin = int(pin_value)
        elif isinstance(pin_value, int) and not isinstance(pin_value, bool):
            accepted_pin = pin_value
        auth_epoch = self._reauth_epoch
        try:
            seq = self._kernel.request(route, pending=pending, opaque=auth_waiter, **kwargs)
        except _CLIENT_EXCEPTIONS as exc:
            detail = f"route={route[0]}.{route[1]}"
            return _err(self._normalize_error(exc, phase="request", detail=detail))

        wait_timeout_s = self._kernel.request_timeout_s
        try:
            result_fn = getattr(auth_waiter, "result", None)
            if callable(result_fn):
                result = result_fn(timeout=wait_timeout_s)
            else:
                result = auth_waiter.get(timeout=wait_timeout_s)
        except (
            TimeoutError,
            concurrent.futures.TimeoutError,
            _QueueEmpty,
        ):
            return _err(E27Timeout("Authenticate response timed out."))
        except _CLIENT_EXCEPTIONS as exc:
            detail = f"route={route[0]}.{route[1]}"
            return _err(self._normalize_error(exc, phase="authenticate_wait", detail=detail))

        if not isinstance(result, dict):
            return _err(ProtocolError("Authenticate response was invalid."))

        result_payload = cast(dict[str, object], result)
        success = result_payload.get("success")
        error_code = result_payload.get("error_code")
        return self._run_on_client_event_loop(
            lambda: self._finish_sync_authenticate_on_loop(
                auth_epoch,
                success=success,
                error_code=error_code,
                accepted_pin=accepted_pin,
                seq=seq,
            ),
            timeout_s=self._kernel.request_timeout_s,
        )

    async def _async_authenticate(
        self, *, pin: int, timeout_s: float | None
    ) -> Result[Mapping[str, Any]]:
        loop = asyncio.get_running_loop()
        self._last_auth_error_code = None
        seq = self._kernel.next_seq()
        expected_route: RouteKey = ("authenticate", "__root__")
        future = self._kernel.pending_responses.create(
            seq,
            command_key="control_authenticate",
            expected_route=expected_route,
            loop=loop,
        )
        sent_event = asyncio.Event()
        self._kernel.register_sent_event(seq, sent_event)

        try:
            timeout_value = timeout_s if timeout_s is not None else self._kernel.request_timeout_s
            self._send_tracked_request(
                future,
                seq,
                "authenticate",
                "__root__",
                {"pin": pin},
                pending=False,
                opaque=None,
                expected_route=expected_route,
                priority=OutboundPriority.HIGH,
                timeout_s=timeout_value,
            )
        except _CLIENT_EXCEPTIONS as exc:
            detail = "route=authenticate.__root__"
            return _err(self._normalize_error(exc, phase="request", detail=detail))

        wait_result = await self._await_kernel_command_response(
            seq=seq,
            command_key="control_authenticate",
            sent_event=sent_event,
            future=future,
            per_attempt_timeout_s=timeout_value,
        )
        if not wait_result.ok:
            return wait_result
        msg = wait_result.data
        if msg is None:
            return _err(ProtocolError("control_authenticate returned no response payload."))

        if not self._has_expected_payload(msg, expected_route):
            return _err(
                ProtocolError(
                    "control_authenticate missing response payload for authenticate.__root__"
                )
            )

        error_code = self._extract_error_code(msg, expected_route)
        self._last_auth_error_code = error_code
        if error_code is not None:
            if error_code == 11008:
                return _err(AuthorizationRequired("Authorization is required for this operation."))
            return _err(E27Error(f"control_authenticate failed with error_code={error_code}"))

        response_payload = self._extract_response_payload(msg, expected_route)
        return _ok(response_payload)

    def pump_once(self, *, timeout_s: float = 0.5) -> Result[dict[str, Any] | None]:
        try:
            msg = self._kernel.session.pump_once(timeout_s=timeout_s)
            return _ok(msg)
        except _CLIENT_EXCEPTIONS as exc:
            return _err(self._normalize_error(exc, phase="pump"))

    @property
    def panel_info(self) -> Any:
        return self._kernel.state.panel

    @property
    def table_info(self) -> Mapping[str, dict[str, object]]:
        return types.MappingProxyType(self._kernel.state.table_info_by_domain)

    @property
    def areas(self) -> Mapping[int, Any]:
        return _FilteredMapping(
            self._kernel.state.areas, self._kernel.state.inventory.configured_areas
        )

    @property
    def zones(self) -> Mapping[int, Any]:
        return _FilteredMapping(
            self._kernel.state.zones, self._kernel.state.inventory.configured_zones
        )

    @property
    def outputs(self) -> Mapping[int, Any]:
        return _FilteredMapping(
            self._kernel.state.outputs,
            _configured_ids_from_table(self._kernel.state, "output"),
        )

    @property
    def lights(self) -> Mapping[int, Any]:
        return _FilteredMapping(
            self._kernel.state.lights,
            _configured_ids_from_table(self._kernel.state, "light"),
        )

    @property
    def barriers(self) -> Mapping[int, StateBarrierState]:
        return _FilteredMapping(
            self._kernel.state.barriers,
            _configured_ids_from_table(self._kernel.state, "barrier"),
        )

    @property
    def locks(self) -> Mapping[int, Any]:
        return _FilteredMapping(
            self._kernel.state.locks,
            _configured_ids_from_table(self._kernel.state, "lock"),
        )

    @property
    def thermostats(self) -> Mapping[int, Any]:
        return _FilteredMapping(
            self._kernel.state.tstats,
            _configured_ids_from_table(self._kernel.state, "tstat"),
        )

    def _normalize_error(
        self,
        exc: BaseException,
        *,
        phase: str | None = None,
        detail: str | None = None,
    ) -> E27Error:
        context = self._error_context(phase=phase, detail=detail)

        # Panel rejected HELLO (client sn not linked / link revoked): re-link, not
        # authenticate. Checked across the whole cause chain first because the session
        # wraps it in SessionProtocolError. Keeps panel_error_code / panel_error_message.
        for err in _iter_causes(exc):
            if isinstance(err, E27HelloLinkRequired):
                return err
            # Full client-link table: an E27ProtocolError subclass, so keep it
            # before the generic protocol -> CryptoError mapping below.
            if isinstance(err, E27LinkSlotsFull):
                return err
            if isinstance(err, E27LinkTimeout):
                return err

        for err in _iter_causes(exc):
            if isinstance(err, E27ProvisioningRequired):
                return AuthorizationRequired(
                    str(err) or "Authorization required.", context=context, cause=err
                )
            if isinstance(err, E27LinkInvalid):
                return InvalidLinkKeys(str(err) or "Invalid link keys.", context=context, cause=err)
            if isinstance(err, (E27AuthFailed, E27ProvisioningTimeout)):
                return InvalidCredentials(
                    str(err) or "Invalid credentials.", context=context, cause=err
                )
            if isinstance(err, E27MissingContext):
                return err
            if isinstance(err, E27ProtocolError):
                return CryptoError(str(err) or "Protocol error.", context=context, cause=err)
            if isinstance(err, E27TransportError):
                return ConnectionLost(str(err) or "Connection lost.", context=context, cause=err)
            if isinstance(err, E27Error):
                return err
            if isinstance(err, KernelNotLinkedError):
                return MissingContext(
                    "Missing required connection context.",
                    context=context,
                    cause=err,
                )
            if isinstance(err, KernelMissingContextError):
                return MissingContext(
                    str(err) or "Missing required connection context.", context=context, cause=err
                )
            if isinstance(err, KernelInvalidPanelError):
                return ProtocolError(str(err) or "Invalid panel entry.", context=context, cause=err)
            if isinstance(err, SessionNotReadyError):
                return E27NotReady(
                    str(err) or "E27 session is not ready.", context=context, cause=err
                )
            if isinstance(err, (OSError, SessionIOError)):
                return ConnectionLost(str(err) or "Connection lost.", context=context, cause=err)
            if isinstance(err, (SessionProtocolError, ValueError)):
                return ProtocolError(str(err) or "Protocol error.", context=context, cause=err)
            if isinstance(err, TimeoutError):
                return E27Timeout(
                    str(err) or "E27 operation timed out.", context=context, cause=err
                )
            if isinstance(err, KernelError):
                if err.__cause__ is not None or err.__context__ is not None:
                    continue
                return E27Error(str(err) or "E27 operation failed.", context=context, cause=err)

        return E27Error(str(exc) or "E27 operation failed.", context=context, cause=exc)

    def _error_context(self, *, phase: str | None, detail: str | None) -> E27ErrorContext:
        host: str | None = None
        port: int | None = None

        session = getattr(self._kernel, "_session", None)
        if session is not None:
            host = session.cfg.host
            port = session.cfg.port

        return E27ErrorContext(
            host=host,
            port=port,
            phase=phase,
            detail=detail,
            session_id=self._kernel.state.panel.session_id,
        )

    @staticmethod
    def _extract_error_code(msg: Mapping[str, Any], expected_route: RouteKey) -> int | None:
        domain, command = expected_route
        domain_obj = msg.get(domain)
        if not isinstance(domain_obj, Mapping):
            return None
        domain_map = cast(Mapping[str, Any], domain_obj)
        payload = domain_map.get(command)
        if isinstance(payload, Mapping):
            payload_map = cast(Mapping[str, Any], payload)
            error_code = payload_map.get("error_code")
            if isinstance(error_code, int) and error_code != 0:
                return error_code
        error_code = domain_map.get("error_code")
        if isinstance(error_code, int) and error_code != 0:
            return error_code
        return None

    @staticmethod
    def _has_expected_payload(msg: Mapping[str, Any], expected_route: RouteKey) -> bool:
        domain, command = expected_route
        domain_obj = msg.get(domain)
        if not isinstance(domain_obj, Mapping):
            return False
        domain_map = cast(Mapping[str, Any], domain_obj)
        if command == "__root__":
            return True
        if command in domain_map:
            return True
        return "error_code" in domain_map

    @staticmethod
    def _extract_response_payload(
        msg: Mapping[str, Any], expected_route: RouteKey
    ) -> Mapping[str, Any]:
        domain, command = expected_route
        domain_obj = msg.get(domain)
        if isinstance(domain_obj, Mapping):
            domain_map = cast(Mapping[str, Any], domain_obj)
            if command == "__root__":
                return dict(domain_map)
            payload = domain_map.get(command)
            if isinstance(payload, Mapping):
                payload_map = cast(Mapping[str, Any], payload)
                return dict(payload_map)
            if payload is not None:
                error_code = domain_map.get("error_code")
                if isinstance(error_code, int):
                    return {"value": payload, "error_code": error_code}
                return {"value": payload}
            return dict(domain_map)
        return dict(msg)

    def _enforce_permissions(
        self,
        command_key: str,
        min_permission: PermissionLevel,
    ) -> E27Error | None:
        del min_permission
        if self._kernel.state.panel.session_id is None:
            return NotAuthenticatedError(f"{command_key}: missing session/encryption key.")
        return None

    @staticmethod
    def _coerce_pin_for_generator(spec: CommandSpec, params: Mapping[str, Any]) -> dict[str, Any]:
        coerced = dict(params)
        pin_value = coerced.get("pin")
        try:
            signature = inspect.signature(spec.generator)
        except (TypeError, ValueError):
            signature = None

        if signature is not None:
            accepts_kwargs = any(
                param.kind is inspect.Parameter.VAR_KEYWORD
                for param in signature.parameters.values()
            )
            pin_param = signature.parameters.get("pin")
            if pin_param is None and "pin" in coerced and not accepts_kwargs:
                coerced.pop("pin", None)
            elif (
                pin_param is not None
                and isinstance(pin_value, str)
                and is_ascii_digit_string(pin_value)
                and _generator_pin_wants_int(spec.generator, pin_param)
            ):
                # The wire field is a JSON integer, so leading zeros are not
                # representable: "0123" is sent as 123.
                coerced["pin"] = int(pin_value)
        return coerced

    def _all_areas_disarmed(self) -> bool:
        areas = list(self._kernel.state.areas.values())
        if not areas:
            return False
        for area in areas:
            state = area.arm_state or area.armed_state
            if self.arm_mode_from_panel_string(state) is not ArmMode.DISARMED:
                return False
        return True

    def _resolve_merge_strategy(
        self,
        strategy: MergeStrategy | None,
    ) -> Callable[..., object] | None:
        if callable(strategy):
            return strategy
        if strategy == "area_configured":
            return make_area_configured_merge(self._kernel.state)
        if strategy == "zone_configured":
            return make_zone_configured_merge(self._kernel.state)
        if strategy == "output_configured":
            return _merge_configured_outputs
        if strategy == "light_configured":
            return _merge_configured_lights
        if strategy == "barrier_configured":
            return _merge_configured_barriers
        if strategy == "lock_configured":
            return _merge_configured_locks
        if strategy == "tstat_configured":
            return _merge_configured_tstats
        if strategy == "output_all_status":
            return _merge_output_status_strings
        if strategy == "rule_blocks":
            return _merge_rule_blocks
        if strategy == "user_configured":
            return _merge_configured_users
        if strategy == "keypad_configured":
            return _merge_configured_keypads
        return None

    @staticmethod
    def _coerce_block_count(value: Any) -> int | None:
        if isinstance(value, int):
            return value if value >= 1 else None
        if isinstance(value, str) and value.isdigit():
            count = int(value)
            return count if count >= 1 else None
        return None


def _resolve_zone_definition(state: Any, value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        entry = getattr(state, "zone_defs_by_id", {}).get(value)
        if isinstance(entry, Mapping):
            entry_map = cast(Mapping[str, Any], entry)
            definition = entry_map.get("definition")
            if definition is not None:
                return str(definition)
    return None


def _stamp_domain(
    prior: frozenset[int] | None, configured: set[int], complete: bool
) -> frozenset[int] | None:
    if prior is not None:
        return prior
    return frozenset(configured) if complete else None


def _merge_output_status_strings(blocks: list[PagedBlock], block_count: int) -> Mapping[str, Any]:
    status_parts: list[str] = []
    for block in blocks:
        status = block.payload.get("status")
        if isinstance(status, str):
            status_parts.append(status)
    return {"status": "".join(status_parts), "block_count": block_count}


def _merge_configured_outputs(blocks: list[PagedBlock], block_count: int) -> Mapping[str, Any]:
    keys = ("outputs", "output_ids", "configured_outputs", "configured_output_ids")
    merged: list[int] = []
    for block in blocks:
        for key in keys:
            value = block.payload.get(key)
            if isinstance(value, list):
                value_list = cast(list[object], value)
                for item in value_list:
                    if isinstance(item, int):
                        merged.append(item)
    return {"outputs": sorted(set(merged)), "block_count": block_count}


def _merge_configured_users(blocks: list[PagedBlock], block_count: int) -> Mapping[str, Any]:
    keys = ("users", "user_ids", "configured_users", "configured_user_ids")
    merged: list[int] = []
    for block in blocks:
        for key in keys:
            value = block.payload.get(key)
            if isinstance(value, list):
                value_list = cast(list[object], value)
                for item in value_list:
                    if isinstance(item, int):
                        merged.append(item)
    return {"users": sorted(set(merged)), "block_count": block_count}


def _merge_configured_lights(blocks: list[PagedBlock], block_count: int) -> Mapping[str, Any]:
    keys = ("lights", "light_ids", "configured_lights", "configured_light_ids")
    merged: list[int] = []
    for block in blocks:
        for key in keys:
            value = block.payload.get(key)
            if isinstance(value, list):
                value_list = cast(list[object], value)
                for item in value_list:
                    if isinstance(item, int):
                        merged.append(item)
    return {"lights": sorted(set(merged)), "block_count": block_count}


def _merge_configured_barriers(blocks: list[PagedBlock], block_count: int) -> Mapping[str, Any]:
    keys = ("barriers", "barrier_ids", "configured_barriers", "configured_barrier_ids")
    merged: list[int] = []
    for block in blocks:
        for key in keys:
            value = block.payload.get(key)
            if isinstance(value, list):
                value_list = cast(list[object], value)
                for item in value_list:
                    if isinstance(item, int):
                        merged.append(item)
    return {"barriers": sorted(set(merged)), "block_count": block_count}


def _merge_configured_locks(blocks: list[PagedBlock], block_count: int) -> Mapping[str, Any]:
    keys = ("locks", "lock_ids", "configured_locks", "configured_lock_ids")
    merged: list[int] = []
    for block in blocks:
        for key in keys:
            value = block.payload.get(key)
            if isinstance(value, list):
                value_list = cast(list[object], value)
                for item in value_list:
                    if isinstance(item, int):
                        merged.append(item)
    return {"locks": sorted(set(merged)), "block_count": block_count}


def _merge_configured_tstats(blocks: list[PagedBlock], block_count: int) -> Mapping[str, Any]:
    keys = ("tstats", "tstat_ids", "configured_tstats", "configured_tstat_ids")
    merged: list[int] = []
    for block in blocks:
        for key in keys:
            value = block.payload.get(key)
            if isinstance(value, list):
                value_list = cast(list[object], value)
                for item in value_list:
                    if isinstance(item, int):
                        merged.append(item)
    return {"tstats": sorted(set(merged)), "block_count": block_count}


def _merge_configured_keypads(blocks: list[PagedBlock], block_count: int) -> Mapping[str, Any]:
    keys = ("keypads", "keypad_ids", "configured_keypads", "configured_keypad_ids")
    merged: list[int] = []
    for block in blocks:
        for key in keys:
            value = block.payload.get(key)
            if isinstance(value, list):
                value_list = cast(list[object], value)
                for item in value_list:
                    if isinstance(item, int):
                        merged.append(item)
    return {"keypads": sorted(set(merged)), "block_count": block_count}


def _merge_rule_blocks(blocks: list[PagedBlock], block_count: int) -> Mapping[str, Any]:
    merged: dict[int, dict[str, object]] = {}
    for block in blocks:
        if block.block_id == 0:
            continue
        data = block.payload.get("data")
        if isinstance(data, str):
            merged[block.block_id] = {"block_id": block.block_id, "data": data}
    rules = [merged[key] for key in sorted(merged)]
    return {"rules": rules, "block_count": block_count}


# Commands sent at most once: no panel-busy resend (the kernel also disables
# transport retries for their routes).
_SEND_ONCE_COMMANDS = frozenset({"barrier_set_status"})


def _optional_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    return None


def _optional_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _v2_barrier_from_state(barrier_id: int, barrier: StateBarrierState) -> V2BarrierState:
    status = barrier.status
    fields = barrier.fields
    return V2BarrierState(
        barrier_id=barrier_id,
        name=barrier.name,
        status=status,
        is_open=barrier_is_open(status),
        tamper=_optional_bool(fields.get("tamper")),
        low_batt=_optional_bool(fields.get("low_batt")),
        rssi=_optional_int(fields.get("rssi")),
    )


# A JSON value as async_raw_request accepts it (checked by _check_raw_json_value).
JsonValue: TypeAlias = "Mapping[str, JsonValue] | list[JsonValue] | str | int | float | bool | None"


def _split_raw_message(message: Mapping[str, Any]) -> tuple[str, str, JsonValue]:
    """Validate a raw message; never echo its values in errors."""
    if not isinstance(message, Mapping):
        raise Elke27InvalidArgument("Raw message must be a mapping.")
    msg = cast(Mapping[str, Any], message)
    if "seq" in msg or "session_id" in msg:
        raise Elke27InvalidArgument("Raw message must not set seq or session_id.")
    if len(msg) != 1:
        raise Elke27InvalidArgument("Raw message must have exactly one domain.")
    domain, body = next(iter(msg.items()))
    if not isinstance(domain, str) or not domain or not isinstance(body, Mapping):
        raise Elke27InvalidArgument("Raw message domain must map to one verb.")
    body_map = cast(Mapping[str, Any], body)
    if len(body_map) != 1:
        raise Elke27InvalidArgument("Raw message domain must map to exactly one verb.")
    verb, payload = next(iter(body_map.items()))
    if not isinstance(verb, str) or not verb or verb == "__root__":
        raise Elke27InvalidArgument("Raw message verb must be a non-empty string.")
    if isinstance(payload, Mapping):
        payload_map = cast(Mapping[str, Any], payload)
        if "seq" in payload_map or "session_id" in payload_map:
            raise Elke27InvalidArgument("Raw message must not set seq or session_id.")
    _check_raw_json_value(payload, depth=0)
    try:
        # The exact encoding the session uses: catches unpaired surrogates and
        # integers too long to convert, so they fail here and not after queueing.
        # A top-level Mapping is sent as dict(payload) by the kernel; encode that.
        encodable: object = (
            dict(cast(Mapping[str, Any], payload)) if isinstance(payload, Mapping) else payload
        )
        json.dumps(encodable, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
            "utf-8"
        )
    except (ValueError, TypeError, UnicodeEncodeError):
        raise Elke27InvalidArgument("Raw message payload cannot be JSON-encoded.") from None
    return domain, verb, cast(JsonValue, payload)


_RAW_JSON_MAX_DEPTH = 32


def _check_raw_json_value(value: object, *, depth: int) -> None:
    """Accept only JSON values: dict, list, str, int, float, bool, None.

    Exact type checks, so a bool is a JSON bool (never an int) and int/float
    subclasses or other objects are refused. Floats must be finite. The top-level
    verb value may be any ``Mapping`` (as before); nested objects must be dicts.
    Errors name only the offending type, never the value (decision 34).
    """
    if depth > _RAW_JSON_MAX_DEPTH:
        raise Elke27InvalidArgument("Raw message payload is nested too deeply.")
    kind = type(value)
    if value is None or kind is bool or kind is int or kind is str:
        return
    if kind is float:
        if not math.isfinite(cast(float, value)):
            raise Elke27InvalidArgument("Raw message payload floats must be finite.")
        return
    if kind is list:
        for item in cast(list[Any], value):
            _check_raw_json_value(item, depth=depth + 1)
        return
    if kind is dict or (depth == 0 and isinstance(value, Mapping)):
        for key, item in cast(Mapping[Any, Any], value).items():
            if type(key) is not str:
                raise Elke27InvalidArgument("Raw message payload object keys must be strings.")
            _check_raw_json_value(item, depth=depth + 1)
        return
    raise Elke27InvalidArgument(f"Raw message payload must be a JSON value (got {kind.__name__}).")


@functools.cache
def raw_route_permission_table() -> dict[RouteKey, PermissionLevel]:
    """Permission by exact (domain, verb) pair, from the command registry.

    Keyed on the pair, never on a joined name, so an unknown route such as
    ``{"net": {"dev_get_list": ...}}`` cannot collide with ``net_dev.get_list``.
    """
    table: dict[RouteKey, PermissionLevel] = {}
    for spec in COMMANDS.values():
        key = canonical_generator_key(spec.generator.__name__)
        table[(spec.domain, spec.command)] = permission_for_generator(key)
    return table


def _raw_route_permission(domain: str, verb: str) -> PermissionLevel | None:
    return raw_route_permission_table().get((domain, verb))
