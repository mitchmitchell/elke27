"""PanelSnapshot.inventory: the ids the panel configured this session (Elk-E27 #172)."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

import elke27_lib
from elke27_lib import PanelInventory
from elke27_lib.client import Elke27Client
from elke27_lib.types import Elke27Event, PanelSnapshot
from test.helpers.inventory_panel import (
    GATE_TIMEOUT_S,
    EventGate,
    InventoryPanelSession,
    connect_inventory_panel,
)

S1_ZONES = [*range(1, 10), *range(14, 44), *range(46, 51)]
S2_ZONES = [zone for zone in S1_ZONES if zone != 40]
SMALL = {"area": [1, 2], "zone": [3, 5, 40], "output": [7]}
ALL_DOMAINS = {
    "area": [1, 2],
    "zone": [3, 5, 40],
    "output": [7],
    "light": [2, 4],
    "barrier": [1],
    "lock": [3],
    "tstat": [2, 6],
}
FIELDS = ("areas", "zones", "outputs", "lights", "barriers", "locks", "thermostats")


class _Observed:
    """Records, on every client event, whether the snapshot's inventory matches READY."""

    def __init__(self, client: Elke27Client) -> None:
        self.client = client
        self.kinds: set[str] = set()
        self.before_ready_with_inventory = 0
        self.before_ready_without_inventory = 0
        self.after_ready_without_inventory = 0
        client.subscribe(self._on_event)

    def _on_event(self, evt: Elke27Event) -> None:
        self.kinds.add(str(evt.raw_type))
        has_inventory = self.client.snapshot.inventory is not None
        if self.client.is_ready:
            self.after_ready_without_inventory += 0 if has_inventory else 1
        elif has_inventory:
            self.before_ready_with_inventory += 1
        else:
            self.before_ready_without_inventory += 1


async def _drop(client: Elke27Client, session: InventoryPanelSession) -> None:
    gone = EventGate(client, lambda: client.snapshot.inventory is None)
    assert session.on_disconnected is not None
    session.on_disconnected(TimeoutError("link lost"))
    await gone.wait()


@pytest.mark.asyncio
async def test_inventory_follows_each_session_and_is_none_before_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    observed = _Observed(client)
    session_one = await connect_inventory_panel(
        monkeypatch, client, {"area": [1], "zone": S1_ZONES, "output": [1]}
    )
    assert client.snapshot.inventory is None
    assert await client.wait_ready(GATE_TIMEOUT_S)
    inventory = client.snapshot.inventory
    assert inventory is not None
    assert 40 in inventory.zones
    assert inventory.zones == frozenset(S1_ZONES)

    await _drop(client, session_one)
    assert client.is_ready is False
    session_two = await connect_inventory_panel(
        monkeypatch, client, {"area": [1], "zone": S2_ZONES, "output": [1]}
    )
    assert session_two is not session_one
    assert client.snapshot.inventory is None
    assert await client.wait_ready(GATE_TIMEOUT_S)
    inventory = client.snapshot.inventory
    assert inventory is not None
    assert 40 not in inventory.zones
    assert inventory.zones == frozenset(S2_ZONES)

    assert observed.before_ready_with_inventory == 0
    assert observed.before_ready_without_inventory > 0
    assert observed.after_ready_without_inventory == 0
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_a_new_client_does_not_inherit_the_previous_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = Elke27Client()
    await connect_inventory_panel(
        monkeypatch, first, {"area": [1], "zone": S1_ZONES, "output": [1]}
    )
    assert await first.wait_ready(GATE_TIMEOUT_S)
    second = Elke27Client()
    await connect_inventory_panel(
        monkeypatch, second, {"area": [1], "zone": S2_ZONES, "output": [1]}
    )
    assert await second.wait_ready(GATE_TIMEOUT_S)
    first_inventory = first.snapshot.inventory
    second_inventory = second.snapshot.inventory
    assert first_inventory is not None
    assert second_inventory is not None
    assert 40 in first_inventory.zones
    assert 40 not in second_inventory.zones
    await first.async_disconnect()
    await second.async_disconnect()


@pytest.mark.asyncio
async def test_inventory_is_the_configured_list_not_every_id_the_snapshot_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    session = await connect_inventory_panel(monkeypatch, client, SMALL)
    assert await client.wait_ready(GATE_TIMEOUT_S)
    holds_99 = EventGate(client, lambda: 99 in client.snapshot.zones)
    session.push({"seq": 0, "zone": {"get_status": {"zone_id": 99, "error_code": 0}}})
    await holds_99.wait()
    inventory = client.snapshot.inventory
    assert inventory is not None
    assert 99 in client.snapshot.zones
    assert 99 not in inventory.zones
    assert inventory.zones == frozenset(SMALL["zone"])
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_a_partial_paged_configured_reply_leaves_the_inventory_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    observed = _Observed(client)
    session = await connect_inventory_panel(
        monkeypatch,
        client,
        {"area": [1], "zone": S1_ZONES, "output": [1]},
        block_count={"zone": 3},
        withhold_block=lambda domain, block: domain == "zone" and block == 3,
    )
    await asyncio.wait_for(session.withheld.wait(), timeout=GATE_TIMEOUT_S)
    announced = EventGate(
        client,
        lambda: {"area_configured_inventory_ready", "output_configured_inventory_ready"}
        <= observed.kinds,
    )
    await announced.wait()
    assert "zone_configured_inventory_ready" not in observed.kinds
    assert client.is_ready is False
    assert client.snapshot.inventory is None
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_each_domain_reports_its_own_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Elke27Client()
    await connect_inventory_panel(monkeypatch, client, ALL_DOMAINS)
    complete = EventGate(
        client,
        lambda: client.snapshot.inventory is not None
        and client.snapshot.inventory.thermostats is not None,
    )
    await complete.wait()
    assert client.snapshot.inventory == PanelInventory(
        areas=frozenset({1, 2}),
        zones=frozenset({3, 5, 40}),
        outputs=frozenset({7}),
        lights=frozenset({2, 4}),
        barriers=frozenset({1}),
        locks=frozenset({3}),
        thermostats=frozenset({2, 6}),
    )
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_a_domain_the_panel_refuses_stays_none_not_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    await connect_inventory_panel(
        monkeypatch, client, {**SMALL, "lock": [3]}, refuse_configured=["light", "lock"]
    )
    assert await client.wait_ready(GATE_TIMEOUT_S)
    inventory = client.snapshot.inventory
    assert inventory is not None
    assert inventory.zones == frozenset(SMALL["zone"])
    assert inventory.lights is None
    assert inventory.locks is None
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_a_domain_that_completes_after_ready_joins_the_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    session = await connect_inventory_panel(monkeypatch, client, SMALL, refuse_configured=["light"])
    assert await client.wait_ready(GATE_TIMEOUT_S)
    inventory = client.snapshot.inventory
    assert inventory is not None
    assert inventory.lights is None

    session.refuse_configured.clear()
    session.ids["light"] = [2, 4]
    joined = EventGate(
        client,
        lambda: client.snapshot.inventory is not None
        and client.snapshot.inventory.lights is not None,
    )
    await client.async_refresh_domain_config("light")
    await joined.wait()
    inventory = client.snapshot.inventory
    assert inventory is not None
    assert inventory.lights == frozenset({2, 4})
    assert inventory.zones == frozenset(SMALL["zone"])
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_snapshot_holds_the_inventory_when_a_late_domain_announces_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    seen_at_announcement: list[PanelInventory | None] = []

    def _on_event(evt: Elke27Event) -> None:
        if evt.raw_type == "light_configured_inventory_ready":
            seen_at_announcement.append(client.snapshot.inventory)

    client.subscribe(_on_event)
    session = await connect_inventory_panel(monkeypatch, client, SMALL, refuse_configured=["light"])
    assert await client.wait_ready(GATE_TIMEOUT_S)
    session.refuse_configured.clear()
    session.ids["light"] = [2, 4]
    announced = EventGate(client, lambda: bool(seen_at_announcement))
    await client.async_refresh_domain_config("light")
    await announced.wait()
    announcement = seen_at_announcement[-1]
    assert announcement is not None
    assert announcement.lights == frozenset({2, 4})
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_inventory_does_not_change_within_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    session = await connect_inventory_panel(monkeypatch, client, {**SMALL, "light": [2, 4]})
    complete = EventGate(
        client,
        lambda: client.snapshot.inventory is not None
        and client.snapshot.inventory.lights is not None,
    )
    await complete.wait()
    before = client.snapshot.inventory

    session.ids["zone"] = [3, 5, 41]
    session.ids["light"] = [9]
    refreshed = EventGate(
        client, lambda: 41 in client.snapshot.zones and 9 in client.snapshot.lights
    )
    await client.async_refresh_domain_config("zone")
    await client.async_refresh_domain_config("light")
    await refreshed.wait()
    assert client.snapshot.inventory == before
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_ready_with_nothing_configured_still_carries_an_empty_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    await connect_inventory_panel(monkeypatch, client, {"area": [], "zone": [], "output": []})
    assert await client.wait_ready(GATE_TIMEOUT_S)
    inventory = client.snapshot.inventory
    assert inventory is not None
    assert inventory.areas == inventory.zones == inventory.outputs == frozenset()
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_every_inventory_field_is_a_frozen_copy_and_the_inventory_hashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    await connect_inventory_panel(monkeypatch, client, ALL_DOMAINS)
    complete = EventGate(
        client,
        lambda: client.snapshot.inventory is not None
        and all(getattr(client.snapshot.inventory, name) is not None for name in FIELDS),
    )
    await complete.wait()
    inventory = client.snapshot.inventory
    assert inventory is not None
    for name in FIELDS:
        assert type(getattr(inventory, name)) is frozenset, name
    assert isinstance(hash(inventory), int)
    await client.async_disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("domain", "field"),
    [("light", "lights"), ("barrier", "barriers"), ("lock", "locks"), ("tstat", "thermostats")],
)
async def test_every_late_domain_is_in_the_snapshot_when_it_announces_itself(
    monkeypatch: pytest.MonkeyPatch, domain: str, field: str
) -> None:
    client = Elke27Client()
    seen: list[object] = []

    def _on_event(evt: object) -> None:
        if getattr(evt, "raw_type", None) == f"{domain}_configured_inventory_ready":
            inventory = client.snapshot.inventory
            seen.append(None if inventory is None else getattr(inventory, field))

    client.subscribe(_on_event)
    session = await connect_inventory_panel(monkeypatch, client, SMALL, refuse_configured=[domain])
    assert await client.wait_ready(GATE_TIMEOUT_S)
    inventory = client.snapshot.inventory
    assert inventory is not None
    assert getattr(inventory, field) is None
    session.refuse_configured.clear()
    session.ids[domain] = [2, 4]
    announced = EventGate(client, lambda: bool(seen))
    await client.async_refresh_domain_config(domain)
    await announced.wait()
    assert seen[-1] == frozenset({2, 4})
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_each_optional_domain_waits_for_its_own_completeness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    await connect_inventory_panel(
        monkeypatch, client, ALL_DOMAINS, refuse_configured=["barrier", "tstat"]
    )
    assert await client.wait_ready(GATE_TIMEOUT_S)
    settled = EventGate(
        client,
        lambda: client.snapshot.inventory is not None
        and client.snapshot.inventory.lights is not None
        and client.snapshot.inventory.locks is not None,
    )
    await settled.wait()
    inventory = client.snapshot.inventory
    assert inventory is not None
    assert inventory.lights == frozenset({2, 4})
    assert inventory.locks == frozenset({3})
    assert inventory.barriers is None
    assert inventory.thermostats is None
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_areas_and_outputs_do_not_change_within_a_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    session = await connect_inventory_panel(monkeypatch, client, SMALL)
    assert await client.wait_ready(GATE_TIMEOUT_S)
    before = client.snapshot.inventory
    assert before is not None
    session.ids["area"] = [1, 2, 4]
    session.ids["output"] = [7, 8]
    announced: set[str] = set()

    def _on_event(evt: object) -> None:
        announced.add(str(getattr(evt, "raw_type", "")))

    client.subscribe(_on_event)
    refreshed = EventGate(
        client,
        lambda: 4 in client.snapshot.areas and "output_configured_inventory_ready" in announced,
    )
    await client.async_refresh_domain_config("area")
    await client.async_refresh_domain_config("output")
    await refreshed.wait()
    republished = EventGate(client, lambda: 99 in client.snapshot.zones)
    session.push({"seq": 0, "zone": {"get_status": {"zone_id": 99, "error_code": 0}}})
    await republished.wait()
    assert client.snapshot.inventory == before
    await client.async_disconnect()


@pytest.mark.asyncio
async def test_inventory_areas_ignore_an_area_seen_after_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    session = await connect_inventory_panel(monkeypatch, client, SMALL)
    assert await client.wait_ready(GATE_TIMEOUT_S)
    holds_99 = EventGate(client, lambda: 99 in client.snapshot.areas)
    session.push({"seq": 0, "area": {"get_status": {"area_id": 99, "error_code": 0}}})
    await holds_99.wait()
    inventory = client.snapshot.inventory
    assert inventory is not None
    assert 99 not in inventory.areas
    assert inventory.areas == frozenset({1, 2})
    await client.async_disconnect()


def test_a_snapshot_with_no_session_carries_no_inventory() -> None:
    assert PanelSnapshot.empty().inventory is None
    assert Elke27Client().snapshot.inventory is None
    field = {f.name: f for f in dataclasses.fields(PanelSnapshot)}["inventory"]
    assert field.default is None


def test_optional_domains_default_to_unknown_not_empty() -> None:
    inventory = PanelInventory(areas=frozenset(), zones=frozenset(), outputs=frozenset())
    assert inventory.lights is None
    assert inventory.barriers is None
    assert inventory.locks is None
    assert inventory.thermostats is None


def test_panel_inventory_is_exported_from_the_package() -> None:
    assert "PanelInventory" in elke27_lib.__all__
    assert elke27_lib.PanelInventory is PanelInventory


@pytest.mark.asyncio
async def test_an_area_seen_before_ready_is_not_in_the_inventory_unless_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Elke27Client()
    session = await connect_inventory_panel(monkeypatch, client, SMALL)
    holds_99 = EventGate(client, lambda: 99 in client.snapshot.areas)
    session.push({"seq": 0, "area": {"get_status": {"area_id": 99, "error_code": 0}}})
    await holds_99.wait()
    assert await client.wait_ready(GATE_TIMEOUT_S)
    inventory = client.snapshot.inventory
    assert inventory is not None
    assert 99 in client.snapshot.areas
    assert inventory.areas == frozenset({1, 2})
    await client.async_disconnect()
