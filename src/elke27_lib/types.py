"""Public v2 types for Elke27 (HA-first surface)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum


@dataclass(frozen=True, slots=True)
class ClientConfig:
    """
    Immutable client configuration for the v2 public API.

    This config is intended to be provided once at construction time and
    treated as read-only thereafter.
    """

    # None: library default bound (4096, drop oldest). 0: unbounded.
    event_queue_maxlen: int | None = None
    event_queue_size: int = 256
    request_timeout_s: float = 5.0
    outbound_min_interval_s: float = 0.05
    outbound_max_burst: int = 1
    logger_name: str | None = None
    session_wire_log: bool = False
    reauth_on_reconnect: bool = False
    """Re-send the last accepted authenticate PIN once after a reconnect.

    Off by default: the PIN is forgotten when the link drops. When on, the client
    sends one ``control.authenticate`` after every reconnect, whatever the outage
    length. A disconnect, close or link drop cancels a re-auth still in flight;
    its outcome never restores the PIN (a link drop logs one WARNING, no PIN).
    If the panel refuses
    it, returns an error, or does not reply within the normal request timeout
    (no reply counts as a refusal), the client logs one WARNING with the error
    code only (never the PIN), marks itself not authenticated
    (``Elke27Client.authenticated`` is False) and never re-sends that PIN.
    """


@dataclass(frozen=True, slots=True)
class DiscoveredPanel:
    """
    Immutable discovery result for a single panel.
    """

    host: str
    port: int
    tls_port: int | None = None
    panel_name: str | None = None
    panel_serial: str | None = None
    panel_mac: str | None = None


@dataclass(frozen=True, slots=True)
class LinkKeys:
    """
    Immutable link keys used for subsequent connections.
    """

    tempkey_hex: str = field(repr=False)
    linkkey_hex: str = field(repr=False)
    linkhmac_hex: str = field(repr=False)

    def to_json(self) -> dict[str, str]:
        """Return a JSON-serializable representation (no redaction applied).

        Contains secrets: the result holds the raw link keys. Store it only in
        protected config storage and never log it.
        """
        return {
            "tempkey_hex": self.tempkey_hex,
            "linkkey_hex": self.linkkey_hex,
            "linkhmac_hex": self.linkhmac_hex,
        }

    @classmethod
    def from_json(cls, data: dict[str, str]) -> LinkKeys:
        """Create LinkKeys from a JSON-serializable representation."""
        return cls(
            tempkey_hex=str(data.get("tempkey_hex", "")),
            linkkey_hex=str(data.get("linkkey_hex", "")),
            linkhmac_hex=str(data.get("linkhmac_hex", "")),
        )


class EventType(StrEnum):
    """High-level event categories for the v2 public API."""

    READY = "ready"
    DISCONNECTED = "disconnected"
    CONNECTION = "connection"
    PANEL = "panel"
    AREA = "area"
    ZONE = "zone"
    OUTPUT = "output"
    SYSTEM = "system"


@dataclass(frozen=True, slots=True)
class Elke27Event:
    """
    Typed event emitted by the v2 public API.

    Events are immutable. Consumers should treat each event as a point-in-time
    observation rather than a mutable object that can be updated in place.
    """

    event_type: EventType
    data: Mapping[str, object]
    seq: int
    timestamp: datetime
    raw_type: str | None = None


class ArmMode(StrEnum):
    """Arm/disarm modes for areas."""

    DISARMED = "disarmed"
    ARMED_STAY = "armed_stay"
    ARMED_AWAY = "armed_away"
    ARMED_NIGHT = "armed_night"
    ARMED_VACATION = "armed_vacation"


@dataclass(frozen=True, slots=True)
class DelayStateNone:
    """No entry or exit delay is active."""


@dataclass(frozen=True, slots=True)
class DelayStateEntry:
    """Entry delay while armed after a zone trip."""

    seconds: int
    zone: str


@dataclass(frozen=True, slots=True)
class DelayStateExit:
    """Exit delay before the commanded arm mode takes effect."""

    seconds: int


DelayState = DelayStateNone | DelayStateEntry | DelayStateExit

DELAY_NONE = DelayStateNone()


@dataclass(frozen=True, slots=True)
class PanelInfo:
    """
    Immutable panel information snapshot.
    """

    mac: str | None = None
    model: str | None = None
    firmware: str | None = None
    application_firmware: str | None = None
    serial: str | None = None
    panel_name: str | None = None


@dataclass(frozen=True, slots=True)
class TableInfo:
    """
    Immutable snapshot of table metadata.
    """

    areas: int | None = None
    zones: int | None = None
    outputs: int | None = None
    lights: int | None = None
    barriers: int | None = None
    locks: int | None = None
    tstats: int | None = None


@dataclass(frozen=True, slots=True)
class ZoneDefinition:
    """
    Immutable zone definition snapshot.
    """

    zone_id: int
    name: str | None = None
    definition: str | None = None
    zone_type: str | None = None
    kind: str | None = None


@dataclass(frozen=True, slots=True)
class OutputDefinition:
    """
    Immutable output definition snapshot.
    """

    output_id: int
    name: str | None = None


@dataclass(frozen=True, slots=True)
class CsmSnapshot:
    """
    Snapshot of CSM values (treat as immutable).

    domain_csms: normalized per-domain CSMs (e.g., "zone": 123)
    table_csms: normalized per-domain table CSMs (e.g., "zone": 456)
    """

    domain_csms: Mapping[str, int]
    table_csms: Mapping[str, int]
    version: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class CsmDiff:
    """
    Optional diff summary for CSM updates (e.g., in tests).
    """

    changed_domain_csms: set[str]
    changed_table_csms: set[str]


@dataclass(frozen=True, slots=True)
class AreaState:
    """
    Immutable area state snapshot.
    """

    area_id: int
    name: str | None = None
    arm_mode: ArmMode | None = None
    arm_cmd_mode: ArmMode | None = None
    ee_timer: int | None = None
    alarm_zone: str | None = None
    ready: bool | None = None
    alarm_active: bool | None = None
    chime: bool | None = None
    ready_status: str | None = None
    alarm_memory: bool | None = None
    trouble_status: str | None = None
    night_arm_supported: bool = False
    delay_state: DelayState = DELAY_NONE

    @property
    def arming(self) -> bool:
        """True during exit delay (panel ``ee_timer`` while ``arm_state`` lags ``arm_cmd_state``)."""
        return isinstance(self.delay_state, DelayStateExit)

    @property
    def entry_delay(self) -> bool:
        """True during entry delay (armed, non-zero ``ee_timer``, non-empty ``alarm_zone``)."""
        return isinstance(self.delay_state, DelayStateEntry)


@dataclass(frozen=True, slots=True)
class ZoneState:
    """
    Immutable zone state snapshot.
    """

    zone_id: int
    name: str | None = None
    area_id: int | None = None
    open: bool | None = None
    bypassed: bool | None = None
    trouble: bool | None = None
    alarm: bool | None = None
    tamper: bool | None = None
    low_battery: bool | None = None


@dataclass(frozen=True, slots=True)
class OutputState:
    """
    Immutable output state snapshot.
    """

    output_id: int
    name: str | None = None
    state: bool | None = None


@dataclass(frozen=True, slots=True)
class LightState:
    """
    Immutable light state snapshot.
    """

    light_id: int
    name: str | None = None
    state: bool | None = None
    level: int | None = None


@dataclass(frozen=True, slots=True)
class BarrierState:
    """
    Immutable barrier state snapshot.
    """

    barrier_id: int
    name: str | None = None
    status: str | None = None
    # Normalised open/closed: True for OPEN, False for CLOSE/CLOSED, None for
    # STOPPED or anything else (no travel state is inferred). Raw ``status`` is kept.
    is_open: bool | None = None
    tamper: bool | None = None
    low_batt: bool | None = None
    rssi: int | None = None


@dataclass(frozen=True, slots=True)
class LockState:
    """
    Immutable lock state snapshot.
    """

    lock_id: int
    name: str | None = None
    status: str | None = None
    locked: bool | None = None


@dataclass(frozen=True, slots=True)
class ThermostatState:
    """
    Immutable thermostat state snapshot.
    """

    tstat_id: int
    name: str | None = None
    # Degrees as reported by the panel, scaled by the status "prec" precision
    # (whole numbers when precision is 0, which is the common case).
    temperature: int | float | None = None
    cool_setpoint: int | float | None = None
    heat_setpoint: int | float | None = None
    mode: str | None = None
    fan_mode: str | None = None
    humidity: int | float | None = None


@dataclass(frozen=True, slots=True)
class PanelInventory:
    """
    The ids the panel reported as configured for the current session.

    ``areas``, ``zones`` and ``outputs`` are always present: a snapshot carries a
    ``PanelInventory`` only once those three lists are complete. ``lights``,
    ``barriers``, ``locks``, ``thermostats``, ``users`` and ``keypads`` are
    ``None`` while that domain's
    configured list has not completed in this session (the panel may not
    answer for it), and are never an empty guess. An id absent from a set that is
    not ``None`` is not configured on the panel, even when the matching
    ``PanelSnapshot`` map holds it because the id was only asked about.
    """

    areas: frozenset[int]
    zones: frozenset[int]
    outputs: frozenset[int]
    lights: frozenset[int] | None = None
    barriers: frozenset[int] | None = None
    locks: frozenset[int] | None = None
    thermostats: frozenset[int] | None = None
    users: frozenset[int] | None = None
    keypads: frozenset[int] | None = None


@dataclass(frozen=True, slots=True)
class PanelSnapshot:
    """
    Immutable, atomic snapshot of panel state.

    The snapshot is replaced wholesale when new data is available. Consumers
    should treat the entire snapshot as immutable and replace references when
    updated rather than mutating fields in place.

    ``inventory`` is ``None`` until the session is READY and is stamped in the same
    snapshot that READY makes true; see ``PanelInventory``.
    """

    panel: PanelInfo
    table_info: TableInfo
    areas: Mapping[int, AreaState]
    zones: Mapping[int, ZoneState]
    zone_definitions: Mapping[int, ZoneDefinition]
    outputs: Mapping[int, OutputState]
    output_definitions: Mapping[int, OutputDefinition]
    lights: Mapping[int, LightState]
    barriers: Mapping[int, BarrierState]
    locks: Mapping[int, LockState]
    thermostats: Mapping[int, ThermostatState]
    version: int
    updated_at: datetime
    stale: bool = False
    stale_area_ids: frozenset[int] = frozenset()
    stale_zone_ids: frozenset[int] = frozenset()
    inventory: PanelInventory | None = None

    @classmethod
    def empty(cls) -> PanelSnapshot:
        """Return an empty snapshot placeholder."""
        return cls(
            panel=PanelInfo(),
            table_info=TableInfo(),
            areas={},
            zones={},
            zone_definitions={},
            outputs={},
            output_definitions={},
            lights={},
            barriers={},
            locks={},
            thermostats={},
            version=0,
            updated_at=datetime.min.replace(tzinfo=UTC),
            stale=False,
            stale_area_ids=frozenset(),
            stale_zone_ids=frozenset(),
            inventory=None,
        )

    @property
    def faulted_zones(self) -> tuple[ZoneState, ...]:
        """Return open, non-bypassed zones."""
        return tuple(
            zone for zone in self.zones.values() if zone.open is True and zone.bypassed is not True
        )


Area = AreaState
Zone = ZoneState
Snapshot = PanelSnapshot


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Outcome of a successful arm, disarm or zone-bypass command.

    ``status_refresh_ok`` is ``True`` when a follow-up status read succeeded, or
    when the reply already carried confirmed state and was published into
    ``get_snapshot()`` before the command deadline; ``False`` when the panel
    accepted the command but the follow-up read failed or the confirmed reply
    missed the publication deadline (the entity is marked stale); and ``None``
    when no refresh applied. See ``docs/CLIENT_CONTRACT.md``. Failures still
    raise the public ``Elke27*`` exceptions; this is only returned on success.
    """

    route: str
    status_refresh_ok: bool | None = None

    @property
    def refreshed(self) -> bool:
        """True only when the post-command status is confirmed."""
        return self.status_refresh_ok is True


_BARRIER_OPEN_STATUSES = frozenset({"OPEN"})
_BARRIER_CLOSED_STATUSES = frozenset({"CLOSE", "CLOSED"})


def barrier_is_open(status: object) -> bool | None:
    """Map a raw barrier status to open (True), closed (False) or unknown (None)."""
    if not isinstance(status, str):
        return None
    normalized = status.strip().upper()
    if normalized in _BARRIER_OPEN_STATUSES:
        return True
    if normalized in _BARRIER_CLOSED_STATUSES:
        return False
    return None
