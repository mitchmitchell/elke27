"""``elke27_lib.testing.SimulatedPanel`` drives a real client through its public API (#229)."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading

import pytest

from elke27_lib.client import Elke27Client
from elke27_lib.errors import Elke27Error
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
DOC_ARM_STATES = (
    "DISARMED",
    "ARMED_STAY",
    "ARMED_AWAY",
    "ARMED_STAY_INST",
    "ARMED_VACATION",
    "ALARM_MEM",
)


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


@pytest.mark.parametrize("arm_state", DOC_ARM_STATES)
@pytest.mark.asyncio
async def test_each_documented_arm_state_reaches_the_client_unchanged(arm_state: str) -> None:
    panel = SimulatedPanel(
        areas={1: SimulatedArea("Area 1", arm_state=arm_state)},
        zones={1: SimulatedZone("Zone 1")},
    )
    client = await _connected(panel)

    assert client.state.areas[1].arm_state == arm_state
    assert client.get_snapshot().areas[1].arm_mode is Elke27Client.arm_mode_from_panel_string(
        arm_state
    )

    await client.async_disconnect()


@pytest.mark.asyncio
async def test_arm_and_bypass_through_the_client_change_the_panel_and_the_snapshot() -> None:
    panel = _small_panel()
    client = await _connected(panel)
    write_replies: list[ZoneStatusUpdated] = []

    def _on_event(evt: Event) -> None:
        if isinstance(evt, ZoneStatusUpdated) and evt.route == ("zone", "set_status"):
            write_replies.append(evt)

    client.subscribe_typed(_on_event)

    await client.async_arm_area(1, mode=ArmMode.ARMED_AWAY, pin=PIN)
    await client.async_set_zone_bypass(2, bypassed=True, pin=PIN)

    snapshot = client.get_snapshot()
    assert snapshot.areas[1].arm_mode is ArmMode.ARMED_AWAY
    assert (snapshot.zones[1].bypassed, snapshot.zones[2].bypassed) == (False, True)
    assert [(evt.zone_id, evt.status_confirmed) for evt in write_replies] == [(2, True)]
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
    """A report queued before the drop never arrives, and the failed arm never reaches the panel."""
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
    with pytest.raises(Elke27Error):
        await client.async_arm_area(1, mode=ArmMode.ARMED_AWAY, pin=PIN)
    assert (await _connected(panel)).get_snapshot().areas[1].arm_mode is ArmMode.DISARMED

    await client.async_disconnect()


@pytest.mark.asyncio
async def test_connect_and_disconnect_start_no_threads() -> None:
    """The thread set never changes: no e27- thread, and no other thread, is started or left.

    The loop's default executor is warmed first, because the kernel may use
    ``asyncio.to_thread``, which Home Assistant's cleanup check allows.
    """
    await asyncio.to_thread(int)
    before = set(threading.enumerate())

    client = await _connected(_small_panel())
    at_ready = set(threading.enumerate())
    await client.async_disconnect()
    after = set(threading.enumerate())

    assert at_ready == before
    assert after == before
    assert not [t.name for t in at_ready | after if t.name.startswith("e27-") and t not in before]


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
