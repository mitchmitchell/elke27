"""``elke27_lib.testing.SimulatedPanel`` drives a real client through its public API (#229)."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from elke27_lib.client import Elke27Client
from elke27_lib.errors import Elke27ProtocolError
from elke27_lib.events import AreaStatusUpdated, ConnectionStateChanged, Event, ZoneStatusUpdated
from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
from elke27_lib.types import ArmMode, ClientConfig, LinkKeys

LINK_KEYS = LinkKeys("aa", "bb", "cc")
READY_TIMEOUT_S = 5.0
PIN = "1234"
AREAS = {
    1: SimulatedArea("Area 1"),
    2: SimulatedArea("Area 2", arm_state="ARMED_AWAY", ready=False),
}
ZONES = {
    1: SimulatedZone("Zone 1", open=True),
    2: SimulatedZone("Zone 2", bypassed=True),
    5: SimulatedZone("Zone 5", area_id=2, definition="BURG INT"),
}
DOC_ARM_STATES: dict[str, ArmMode | None] = {
    "DISARMED": ArmMode.DISARMED,
    "ARMED_STAY": ArmMode.ARMED_STAY,
    "ARMED_AWAY": ArmMode.ARMED_AWAY,
    "ARMED_STAY_INST": ArmMode.ARMED_NIGHT,
    "ARMED_VACATION": ArmMode.ARMED_VACATION,
    "ALARM_MEM": None,
}
NO_THREADS_SCRIPT = """
import asyncio, json, threading
from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
from elke27_lib.types import LinkKeys

def names():
    return sorted(thread.name for thread in threading.enumerate())

async def main():
    await asyncio.to_thread(int)
    before = names()
    panel = SimulatedPanel(areas={1: SimulatedArea("Area 1")}, zones={1: SimulatedZone("Zone 1")})
    client = panel.make_client()
    await client.async_connect("panel.invalid", 2101, LinkKeys("aa", "bb", "cc"))
    assert await client.wait_ready(5.0)
    at_ready = names()
    await client.async_disconnect()
    print(json.dumps([before, at_ready, names()]))

asyncio.run(main())
"""


def _small_panel() -> SimulatedPanel:
    return SimulatedPanel(
        areas={1: SimulatedArea("Area 1")},
        zones={1: SimulatedZone("Zone 1"), 2: SimulatedZone("Zone 2")},
    )


async def _connected(panel: SimulatedPanel, config: ClientConfig | None = None) -> Elke27Client:
    client = panel.make_client(config)
    await client.async_connect("panel.invalid", 2101, LINK_KEYS)
    assert await client.wait_ready(READY_TIMEOUT_S)
    return client


def _assert_scripted_state(client: Elke27Client) -> None:
    snapshot = client.get_snapshot()
    assert {
        area_id: (area.name, area.arm_mode, area.ready, area.alarm_zone)
        for area_id, area in snapshot.areas.items()
    } == {
        1: ("Area 1", ArmMode.DISARMED, True, ""),
        2: ("Area 2", ArmMode.ARMED_AWAY, False, ""),
    }
    assert {
        zone_id: (zone.name, zone.area_id, zone.open, zone.bypassed)
        for zone_id, zone in snapshot.zones.items()
    } == {
        1: ("Zone 1", 1, True, False),
        2: ("Zone 2", 1, False, True),
        5: ("Zone 5", 2, False, False),
    }
    assert {
        zone_id: definition.definition for zone_id, definition in snapshot.zone_definitions.items()
    } == {1: "BURG PERIM INST", 2: "BURG PERIM INST", 5: "BURG INT"}


@pytest.mark.asyncio
async def test_connect_reaches_ready_with_the_scripted_areas_and_zones() -> None:
    """The bootstrap state and the status characters of a bulk refresh both match the script."""
    client = await _connected(SimulatedPanel(areas=AREAS, zones=ZONES))

    _assert_scripted_state(client)
    assert (await client.async_execute("zone_get_all_zones_status")).ok
    _assert_scripted_state(client)

    await client.async_disconnect()


@pytest.mark.parametrize(("arm_state", "expected"), DOC_ARM_STATES.items())
@pytest.mark.asyncio
async def test_each_documented_arm_state_reaches_the_client_unchanged(
    arm_state: str, expected: ArmMode | None
) -> None:
    panel = SimulatedPanel(
        areas={1: SimulatedArea("Area 1", arm_state=arm_state)},
        zones={1: SimulatedZone("Zone 1")},
    )
    client = await _connected(panel)

    assert client.state.areas[1].arm_state == arm_state
    assert client.get_snapshot().areas[1].arm_mode is expected

    await client.async_disconnect()


@pytest.mark.asyncio
async def test_arm_and_bypass_confirm_through_the_status_reports() -> None:
    """The write replies carry only ids; the new state arrives in the seq=0 reports."""
    panel = _small_panel()
    client = await _connected(panel)
    seen: list[tuple[str, str, int, bool]] = []

    def _on_event(evt: Event) -> None:
        if isinstance(evt, ZoneStatusUpdated):
            seen.append(("zone", evt.classification, evt.zone_id, evt.status_confirmed))
        elif isinstance(evt, AreaStatusUpdated):
            seen.append(("area", evt.classification, evt.area_id, evt.status_confirmed))

    client.subscribe_typed(_on_event)

    await client.async_arm_area(1, mode=ArmMode.ARMED_AWAY, pin=PIN)
    await client.async_set_zone_bypass(2, bypassed=True, pin=PIN)

    snapshot = client.get_snapshot()
    assert snapshot.areas[1].arm_mode is ArmMode.ARMED_AWAY
    assert (snapshot.zones[1].bypassed, snapshot.zones[2].bypassed) == (False, True)
    assert [event for event in seen if event[0] == "area"][:2] == [
        ("area", "RESPONSE", 1, False),
        ("area", "BROADCAST", 1, True),
    ]
    assert [event for event in seen if event[0] == "zone"][:2] == [
        ("zone", "BROADCAST", 2, True),
        ("zone", "RESPONSE", 2, False),
    ]
    fresh = (await _connected(panel)).get_snapshot()
    assert fresh.areas[1].arm_mode is ArmMode.ARMED_AWAY
    assert (fresh.zones[1].bypassed, fresh.zones[2].bypassed) == (False, True)

    await client.async_disconnect()


@pytest.mark.asyncio
async def test_set_zone_and_set_area_push_one_status_report_each() -> None:
    panel = _small_panel()
    client = await _connected(panel)
    other = await _connected(panel)
    events: list[Event] = []
    client.subscribe_typed(events.append)

    panel.set_zone(2, bypassed=True)
    await panel.settled()

    assert client.get_snapshot().zones[2].bypassed is True
    assert other.get_snapshot().zones[2].bypassed is True
    assert [evt.zone_id for evt in events if isinstance(evt, ZoneStatusUpdated)] == [2]

    events.clear()
    panel.set_area(1, arm_state="ARMED_STAY", ready=False, alarm_zone="")
    await panel.settled()

    area = client.get_snapshot().areas[1]
    assert (area.arm_mode, area.ready) == (ArmMode.ARMED_STAY, False)
    assert [evt.area_id for evt in events if isinstance(evt, AreaStatusUpdated)] == [1]

    await client.async_disconnect()
    await other.async_disconnect()


@pytest.mark.asyncio
async def test_a_route_outside_the_scope_gets_no_reply() -> None:
    client = await _connected(_small_panel())

    result = await client.async_execute("system_get_trouble", timeout_s=0.05)

    assert result.ok is False
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_drop_link_disconnects_and_a_later_command_sends_nothing() -> None:
    """A report queued before the drop never arrives, and the failed arm never reaches the panel.

    The arm raises ``Elke27ProtocolError`` today. elke27#231 tracks changing that to
    ``Elke27DisconnectedError``; this assertion changes with that fix.
    """
    panel = _small_panel()
    client = await _connected(panel)
    events: list[Event] = []
    client.subscribe_typed(events.append)

    panel.set_zone(1, open=True)
    panel.drop_link()
    await panel.settled()

    assert client.is_ready is False
    assert [evt.connected for evt in events if isinstance(evt, ConnectionStateChanged)] == [False]
    assert client.get_snapshot().zones[1].open is False
    with pytest.raises(Elke27ProtocolError) as caught:
        await client.async_arm_area(1, mode=ArmMode.ARMED_AWAY, pin=PIN)
    assert type(caught.value) is Elke27ProtocolError
    assert (await _connected(panel)).get_snapshot().areas[1].arm_mode is ArmMode.DISARMED

    await client.async_disconnect()


def test_connect_and_disconnect_start_no_threads() -> None:
    """A fresh interpreter, so threads left by earlier tests cannot hide a new one.

    The default executor is warmed first, because the kernel may use ``asyncio.to_thread``,
    which Home Assistant's cleanup check allows. Any e27- thread, such as one from the
    connect pool, appears in the later lists and fails the comparison.
    """
    out = subprocess.run(
        [sys.executable, "-c", NO_THREADS_SCRIPT],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    before, at_ready, after = json.loads(out)

    assert at_ready == before
    assert after == before
    assert not [name for name in at_ready + after if name.startswith("e27-")]


@pytest.mark.asyncio
async def test_two_panels_in_one_loop_keep_independent_state() -> None:
    first = SimulatedPanel(areas={1: SimulatedArea("First")}, zones={1: SimulatedZone("Zone A")})
    second = SimulatedPanel(areas={1: SimulatedArea("Second")}, zones={1: SimulatedZone("Zone B")})
    first_client = await _connected(first, ClientConfig(logger_name="test.simulated.first"))
    second_client = await _connected(second)

    await first_client.async_arm_area(1, mode=ArmMode.ARMED_AWAY, pin=PIN)
    second.set_zone(1, bypassed=True)
    await second.settled()

    first_view, second_view = first_client.get_snapshot(), second_client.get_snapshot()
    assert (first_view.areas[1].name, second_view.areas[1].name) == ("First", "Second")
    assert (first_view.areas[1].arm_mode, second_view.areas[1].arm_mode) == (
        ArmMode.ARMED_AWAY,
        ArmMode.DISARMED,
    )
    assert (first_view.zones[1].bypassed, second_view.zones[1].bypassed) == (False, True)

    await first_client.async_disconnect()
    await second_client.async_disconnect()


def test_importing_the_testing_module_does_not_import_pytest() -> None:
    code = "import sys, elke27_lib.testing; sys.exit('pytest' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


@pytest.mark.asyncio
async def test_a_panel_built_with_a_serial_reports_it() -> None:
    panel = SimulatedPanel(
        areas={1: SimulatedArea("Area 1")}, zones={1: SimulatedZone("Zone 1")}, serial="E27SN-0042"
    )
    client = await _connected(panel)

    assert client.get_snapshot().panel.serial == "E27SN-0042"
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_a_panel_without_a_serial_reports_none() -> None:
    client = await _connected(_small_panel())

    assert client.get_snapshot().panel.serial is None
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_two_panels_report_their_own_serials() -> None:
    first, second = (
        SimulatedPanel(
            areas={1: SimulatedArea("Area 1")}, zones={1: SimulatedZone("Zone 1")}, serial=serial
        )
        for serial in ("E27SN-0001", "E27SN-0002")
    )
    first_client, second_client = await _connected(first), await _connected(second)

    assert (
        first_client.get_snapshot().panel.serial,
        second_client.get_snapshot().panel.serial,
    ) == (
        "E27SN-0001",
        "E27SN-0002",
    )
    await first_client.async_disconnect()
    await second_client.async_disconnect()
