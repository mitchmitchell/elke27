"""Elke27 v2 public API surface."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .hub_loop import Elke27Hub

from .discovery import async_discover_host, normalize_panel_mac
from .errors import (
    Elke27AuthError,
    Elke27CodeRejectedError,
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
    Elke27ProtocolError,
    Elke27SnapshotPublicationError,
    Elke27StayInstantRequiredError,
    Elke27TimeoutError,
    Elke27TransientError,
)
from .redact import redact_for_diagnostics
from .types import (
    Area,
    AreaState,
    ArmMode,
    BarrierState,
    ClientConfig,
    CommandResult,
    CsmSnapshot,
    DelayState,
    DelayStateEntry,
    DelayStateExit,
    DelayStateNone,
    DiscoveredPanel,
    Elke27Event,
    EventType,
    LightState,
    LinkKeys,
    LockState,
    OutputDefinition,
    OutputState,
    PanelInfo,
    PanelInventory,
    PanelSnapshot,
    Snapshot,
    TableInfo,
    ThermostatState,
    Zone,
    ZoneDefinition,
    ZoneState,
)


def __getattr__(name: str) -> Any:
    if name == "Elke27Client":
        module = importlib.import_module(".client", __name__)
        return module.Elke27Client
    if name == "Elke27Hub":
        module = importlib.import_module(".hub_loop", __name__)
        return module.Elke27Hub
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "CommandResult",
    "ClientConfig",
    "DiscoveredPanel",
    "LinkKeys",
    "Snapshot",
    "PanelInventory",
    "PanelSnapshot",
    "CsmSnapshot",
    "PanelInfo",
    "TableInfo",
    "Area",
    "AreaState",
    "DelayState",
    "DelayStateEntry",
    "DelayStateExit",
    "DelayStateNone",
    "Zone",
    "ZoneState",
    "OutputState",
    "LightState",
    "BarrierState",
    "LockState",
    "ThermostatState",
    "ZoneDefinition",
    "OutputDefinition",
    "ArmMode",
    "Elke27Event",
    "EventType",
    "Elke27Error",
    "Elke27TransientError",
    "Elke27ConnectionError",
    "Elke27CodeRejectedError",
    "Elke27CommandOutcomeUnknownError",
    "Elke27TimeoutError",
    "Elke27DisconnectedError",
    "Elke27AuthError",
    "Elke27LinkRequiredError",
    "Elke27LinkTimeoutError",
    "Elke27LinkSlotsFullError",
    "Elke27PinRequiredError",
    "Elke27PermissionError",
    "Elke27ProtocolError",
    "Elke27SnapshotPublicationError",
    "Elke27PanelError",
    "Elke27CryptoError",
    "Elke27InvalidArgument",
    "Elke27NightArmFirmwareTooOldError",
    "Elke27PanelApplicationFirmwareUnknownError",
    "Elke27StayInstantRequiredError",
    "Elke27Hub",
    "redact_for_diagnostics",
    "async_discover_host",
    "normalize_panel_mac",
]
