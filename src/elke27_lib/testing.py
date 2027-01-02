"""In-process panel simulator for tests of code built on ``Elke27Client``.

``SimulatedPanel`` holds scripted area and zone state and answers a real
``Elke27Client``: its bootstrap, ``control.authenticate``, arming and zone bypass,
with replies built from the documented field names. It opens no sockets and starts
no threads; every reply and status report is handed to the client on the running
event loop.

Areas and zones are scripted with ``SimulatedArea`` and ``SimulatedZone``. Every
other domain is configured empty. Configured lists are paged like a real panel's,
``configured_page_size`` ids per block (16 by default). ``set_reply_filter`` and
``send`` let a test delay, change, repeat or drop replies.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from .client import Elke27Client
from .const import E27ErrorCode
from .errors import ConnectionLost
from .linking_thread import E27Identity
from .session_thread import Session, SessionConfig, SessionInfo, SessionState
from .types import ClientConfig

__all__ = ["SimulatedArea", "SimulatedPanel", "SimulatedZone"]

_OK = int(E27ErrorCode.ELKERR_NONE)
_APP_FIRMWARE = (5 << 8) | 37
_TABLE_ELEMENTS = 64
_PLACEHOLDER_SERIAL = "000000000000"
_TABLE_DOMAINS = ("area", "zone", "output", "light", "barrier", "lock", "tstat")
_CONFIGURED_KEYS: Mapping[str, str] = {
    "area": "areas",
    "zone": "zones",
    "output": "outputs",
    "light": "lights",
    "barrier": "barriers",
    "lock": "locks",
    "tstat": "tstats",
    "user": "users",
    "keypad": "keypads",
}
_CSM_FIELDS = (
    "network_csm",
    "area_csm",
    "user_group_csm",
    "user_csm",
    "zone_csm",
    "keyfob_csm",
    "system_csm",
    "wltx_csm",
    "output_csm",
    "cs_param_csm",
    "flag_csm",
    "pir_flag_csm",
    "user_value_csm",
    "register_csm",
    "rule_csm",
    "task_csm",
    "light_csm",
    "lock_csm",
    "tstat_csm",
    "barrier_csm",
    "win_cover_csm",
    "timer_csm",
    "zwave_csm",
    "bus_io_dev_csm",
    "keypad_csm",
    "wgnd_csm",
    "sounder_csm",
    "repeater_csm",
)

_Body = dict[str, Any]
_Route = Callable[[Mapping[str, Any]], _Body]
_ReplyFilter = Callable[[Mapping[str, Any], Mapping[str, Any]], Sequence[Mapping[str, Any]]]


@dataclass(frozen=True, slots=True)
class SimulatedArea:
    """Scripted state of one area.

    ``arm_state`` is a documented ``area.get_status`` value such as ``DISARMED`` or
    ``ARMED_AWAY``. ``ready`` is reported as ``ready_status`` ``RDY_AWAY`` or
    ``RDY_NOT``.
    """

    name: str
    arm_state: str = "DISARMED"
    ready: bool = True
    alarm_zone: str = ""


@dataclass(frozen=True, slots=True)
class SimulatedZone:
    """Scripted state of one zone.

    ``open`` and ``bypassed`` set the zone's status character in
    ``zone.get_all_zones_status`` and its ``zone.get_status`` fields. A bypassed
    zone reports the bypassed status character whether or not it is open.
    """

    name: str
    area_id: int = 1
    definition: str = "BURG PERIM INST"
    open: bool = False
    bypassed: bool = False


def _status_char(zone: SimulatedZone) -> str:
    physical = 1 if zone.open else 2
    logical = 3 if zone.bypassed else 2 if zone.open else 0
    return format(logical << 2 | physical, "X")


def _command(sent: Mapping[str, Any]) -> tuple[str, str, Mapping[str, Any]]:
    ((domain, body),) = ((k, v) for k, v in sent.items() if k not in ("seq", "session_id"))
    ((command, payload),) = body.items()
    return domain, command, payload if isinstance(payload, Mapping) else {}


class _InProcessSession(Session):
    """A session whose panel is a ``SimulatedPanel`` in the same event loop."""

    def __init__(
        self,
        cfg: SessionConfig,
        client_identity: E27Identity,
        link_key_hex: str,
        *,
        session_id: int,
        answer: Callable[[_InProcessSession, Mapping[str, Any]], None],
    ) -> None:
        super().__init__(cfg, client_identity=client_identity, link_key_hex=link_key_hex)
        self.session_id = session_id
        self._answer = answer

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Keep callbacks inline: the simulated panel already runs on this loop."""

    def connect(self) -> SessionInfo:
        self.info = SessionInfo(
            session_id=self.session_id, session_key_hex="00", session_hmac_hex="00"
        )
        self.state = SessionState.ACTIVE
        return self.info

    def enable_outbound_queue(
        self, *, loop: asyncio.AbstractEventLoop, min_interval_s: float, max_burst: int
    ) -> None:
        """Send at once: the simulated link needs no pacing."""

    def start_auto_receive(self) -> None:
        """Nothing to start: replies arrive through ``receive``."""

    def _encode_json(self, obj: dict[str, Any]) -> bytes:
        return json.dumps(obj).encode()

    def _send_all(self, data: bytes) -> None:
        self._answer(self, json.loads(data))

    def receive(self, msg: Mapping[str, Any]) -> None:
        """Hand one panel message to the kernel while this session is active."""
        on_message, on_rx = self.on_message, self.on_rx
        if self.state is not SessionState.ACTIVE or on_message is None or on_rx is None:
            return
        on_rx()
        on_message(dict(msg))


class SimulatedPanel:
    """An in-process E27 panel with scripted areas and zones.

    Every client from ``make_client`` connects to this panel, whatever host, port
    and link keys it passes to ``async_connect``. All state belongs to the
    instance, so panels in one event loop are independent.

    ``serial`` is reported as ``sn`` in ``control.get_version_info``. With ``None`` the
    panel reports a placeholder serial, which the client treats as unknown.

    ``configured_page_size`` is the number of ids in each ``get_configured`` block.
    """

    def __init__(
        self,
        *,
        areas: Mapping[int, SimulatedArea],
        zones: Mapping[int, SimulatedZone],
        serial: str | None = None,
        configured_page_size: int = 16,
    ) -> None:
        if configured_page_size < 1:
            raise ValueError("configured_page_size must be at least 1.")
        self._page_size = configured_page_size
        self._reply_filter: _ReplyFilter | None = None
        self._areas = dict(areas)
        self._serial = serial
        self._zones = dict(zones)
        self._sessions: list[_InProcessSession] = []
        self._in_flight = 0
        self._reports_after_reply: list[tuple[str, _Body]] = []
        self._idle = asyncio.Event()
        self._idle.set()
        self._routes: dict[tuple[str, str], _Route] = {
            ("control", "get_version_info"): self._version_info,
            ("system", "r_u_alive"): self._alive,
            ("area", "get_attribs"): self._area_attribs,
            ("area", "get_status"): self._area_request_status,
            ("area", "set_arm_state"): self._set_arm_state,
            ("zone", "get_attribs"): self._zone_attribs,
            ("zone", "get_defs"): self._zone_defs,
            ("zone", "get_def_flags"): self._zone_def_flags,
            ("zone", "get_all_zones_status"): self._all_zones_status,
            ("zone", "get_status"): self._zone_request_status,
            ("zone", "set_status"): self._set_zone_status,
        }
        for domain in _TABLE_DOMAINS:
            self._routes[(domain, "get_table_info")] = partial(self._table_info, domain)
        for domain in _CONFIGURED_KEYS:
            self._routes[(domain, "get_configured")] = partial(self._configured, domain)

    def make_client(self, config: ClientConfig | None = None) -> Elke27Client:
        """Return a real ``Elke27Client`` whose ``async_connect`` reaches this panel."""
        return Elke27Client(config, session_factory=self._open_session)

    def set_area(
        self,
        area_id: int,
        *,
        arm_state: str | None = None,
        ready: bool | None = None,
        alarm_zone: str | None = None,
    ) -> None:
        """Change an area and push one ``seq=0`` ``area.get_status`` report."""
        area = self._areas[area_id]
        self._areas[area_id] = replace(
            area,
            arm_state=area.arm_state if arm_state is None else arm_state,
            ready=area.ready if ready is None else ready,
            alarm_zone=area.alarm_zone if alarm_zone is None else alarm_zone,
        )
        self._push("area", self._area_status(area_id))

    def set_zone(
        self, zone_id: int, *, open: bool | None = None, bypassed: bool | None = None
    ) -> None:
        """Change a zone and push one ``seq=0`` ``zone.get_status`` report."""
        zone = self._zones[zone_id]
        self._zones[zone_id] = replace(
            zone,
            open=zone.open if open is None else open,
            bypassed=zone.bypassed if bypassed is None else bypassed,
        )
        self._push("zone", self._zone_status(zone_id))

    def set_reply_filter(self, reply_filter: _ReplyFilter | None) -> None:
        """Pass every reply through ``reply_filter`` before it is sent; ``None`` stops.

        ``reply_filter(request, reply)`` gets the client's request and the panel's
        reply, both whole messages with ``seq``, and returns the messages to send now,
        in order: the reply itself, a changed copy, several messages, or none to hold
        or drop it. A held reply can be sent later with ``send``. Status reports are
        not filtered.
        """
        self._reply_filter = reply_filter

    def send(self, message: Mapping[str, Any]) -> None:
        """Send ``message`` unchanged to every connected client, after this returns."""
        for session in self._live_sessions():
            self._deliver_soon(session, message)

    def drop_link(self) -> None:
        """Drop every connected client's link, as a lost TCP connection would.

        Each client is told at once, before this returns.
        """
        for session in self._live_sessions():
            session.handle_disconnect(ConnectionLost("Simulated panel dropped the link."))

    async def settled(self) -> None:
        """Return once every queued reply and status report has been dispatched."""
        while self._in_flight:
            await self._idle.wait()

    def _open_session(
        self, cfg: SessionConfig, client_identity: E27Identity, link_key_hex: str
    ) -> Session:
        session = _InProcessSession(
            cfg,
            client_identity,
            link_key_hex,
            session_id=len(self._sessions) + 1,
            answer=self._answer,
        )
        self._sessions.append(session)
        return session

    def _live_sessions(self) -> list[_InProcessSession]:
        return [s for s in self._sessions if s.state is SessionState.ACTIVE]

    def _answer(self, session: _InProcessSession, sent: Mapping[str, Any]) -> None:
        reply = self._reply(session, sent)
        if reply is not None:
            message = {"seq": sent["seq"], **reply}
            reply_filter = self._reply_filter
            for out in [message] if reply_filter is None else reply_filter(sent, message):
                self._deliver_soon(session, out)
        reports, self._reports_after_reply = self._reports_after_reply, []
        for domain, status in reports:
            self._push(domain, status)

    def _reply(self, session: _InProcessSession, sent: Mapping[str, Any]) -> _Body | None:
        if "authenticate" in sent:
            return {"authenticate": self._authenticate(sent["seq"], session.session_id)}
        domain, command, payload = _command(sent)
        route = self._routes.get((domain, command))
        return None if route is None else {domain: {command: route(payload)}}

    def _push(self, domain: str, status: _Body) -> None:
        for session in self._live_sessions():
            self._deliver_soon(session, {"seq": 0, domain: {"get_status": status}})

    def _deliver_soon(self, session: _InProcessSession, msg: Mapping[str, Any]) -> None:
        self._in_flight += 1
        self._idle.clear()
        asyncio.get_running_loop().call_soon(self._deliver, session, msg)

    def _deliver(self, session: _InProcessSession, msg: Mapping[str, Any]) -> None:
        try:
            session.receive(msg)
        finally:
            self._in_flight -= 1
            if not self._in_flight:
                self._idle.set()

    def _table_info(self, domain: str, payload: Mapping[str, Any]) -> _Body:
        elements = _TABLE_ELEMENTS if domain in ("area", "zone") else 0
        return {
            "table_csm": 0,
            "table_elements": elements,
            "tablesize": elements,
            "increment_size": 1,
            "element_size": 1,
            "error_code": _OK,
        }

    def _configured(self, domain: str, payload: Mapping[str, Any]) -> _Body:
        ids = sorted({"area": self._areas, "zone": self._zones}.get(domain, {}))
        block_id = payload.get("block_id", 1)
        start = (block_id - 1) * self._page_size
        return {
            _CONFIGURED_KEYS[domain]: ids[start : start + self._page_size],
            "block_id": block_id,
            "block_count": max(1, -(-len(ids) // self._page_size)),
            "error_code": _OK,
        }

    def _alive(self, payload: Mapping[str, Any]) -> _Body:
        return {"error_code": _OK}

    def _authenticate(self, seq: int, session_id: int) -> _Body:
        return {
            "seq": seq,
            "session_id": session_id,
            "installer": False,
            "user_id": 1,
            "group_id": 1,
            **dict.fromkeys(_CSM_FIELDS, 0),
            "error_code": _OK,
        }

    def _version_info(self, payload: Mapping[str, Any]) -> _Body:
        return {
            "sn": self._serial or _PLACEHOLDER_SERIAL,
            "hw": "1.0",
            "boot": "1.0",
            "app": _APP_FIRMWARE,
            "db1": 0,
            "db1ver": 0,
            "schema": 0,
            "SSP": "0.0.0",
            "BUILD_DATETIME": "",
            "error_code": _OK,
        }

    def _area_attribs(self, payload: Mapping[str, Any]) -> _Body:
        area_id = payload["area_id"]
        return {
            "area_id": area_id,
            "name": self._areas[area_id].name,
            "flags": 0,
            "kp_single_key_arm": False,
            "entry1_time": 30,
            "exit_time": 60,
            "ext_entry_time": 0,
            "aa_warn_mins": 0,
            "auto_arm_time": 0,
            "auto_arm_level": 0,
            "sounder": 0,
            "error_code": _OK,
        }

    def _area_status(self, area_id: int) -> _Body:
        area = self._areas[area_id]
        bypassed = sum(1 for z in self._zones.values() if z.area_id == area_id and z.bypassed)
        return {
            "area_id": area_id,
            "arm_state": area.arm_state,
            "ready_status": "RDY_AWAY" if area.ready else "RDY_NOT",
            "alarm_zone": area.alarm_zone,
            "alarms": "",
            "alarm_mem": "",
            "zones_bypassed": bypassed,
            "arm_cmd_state": area.arm_state,
            "troubles": "",
            "chime_count": 0,
            "Chime": False,
            "xzn_id": 0,
            "xzn_time": 0,
            "ee_timer": 0,
            "alrm_snd": "",
            "auto_arm_timer": 0,
            "error_code": _OK,
        }

    def _area_request_status(self, payload: Mapping[str, Any]) -> _Body:
        return self._area_status(payload["area_id"])

    def _set_arm_state(self, payload: Mapping[str, Any]) -> _Body:
        area_id = payload["area_id"]
        self._areas[area_id] = replace(self._areas[area_id], arm_state=payload["arm_state"])
        self._reports_after_reply.append(("area", self._area_status(area_id)))
        return {"area_id": area_id, "error_code": _OK}

    def _zone_attribs(self, payload: Mapping[str, Any]) -> _Body:
        zone_id = payload["zone_id"]
        zone = self._zones[zone_id]
        return {
            "zone_id": zone_id,
            "name": zone.name,
            "area_id": zone.area_id,
            "definition": zone.definition,
            "flags": [],
            "error_code": _OK,
        }

    def _definitions(self) -> list[str]:
        return sorted({zone.definition for zone in self._zones.values()})

    def _zone_defs(self, payload: Mapping[str, Any]) -> _Body:
        return {
            "definitions": self._definitions(),
            "block_id": payload.get("block_id", 1),
            "block_count": 1,
            "error_code": _OK,
        }

    def _zone_def_flags(self, payload: Mapping[str, Any]) -> _Body:
        return {"definition": payload["definition"], "flags": [], "error_code": _OK}

    def _all_zones_status(self, payload: Mapping[str, Any]) -> _Body:
        top = max(self._zones, default=0)
        status = "".join(
            _status_char(self._zones[zone_id]) if zone_id in self._zones else "0"
            for zone_id in range(1, top + 1)
        )
        return {"status": status, "error_code": _OK}

    def _zone_status(self, zone_id: int) -> _Body:
        zone = self._zones[zone_id]
        return {
            "zone_id": zone_id,
            "secure_state": "VIOLATED" if zone.open else "NORMAL",
            "contact_state": "OPEN" if zone.open else "EOLR",
            "BYPASSED": zone.bypassed,
            "error_code": _OK,
        }

    def _zone_request_status(self, payload: Mapping[str, Any]) -> _Body:
        return self._zone_status(payload["zone_id"])

    def _set_zone_status(self, payload: Mapping[str, Any]) -> _Body:
        zone_id = payload["zone_id"]
        self._zones[zone_id] = replace(self._zones[zone_id], bypassed=payload["BYPASSED"])
        self._push("zone", self._zone_status(zone_id))
        return {"zone_id": zone_id, "error_code": _OK}
