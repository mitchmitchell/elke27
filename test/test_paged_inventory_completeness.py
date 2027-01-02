"""Paged ``get_configured`` transfers deliver a complete list or nothing (#236).

Every test drives a real ``Elke27Client`` against ``SimulatedPanel`` with 20 zones
paged 16 per block, and changes only the panel's replies.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any

import pytest

from elke27_lib.client import Elke27Client
from elke27_lib.errors import ProtocolError
from elke27_lib.events import (
    ApiError,
    AuthorizationRequiredEvent,
    Event,
    ZoneConfiguredUpdated,
)
from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
from elke27_lib.types import ClientConfig, LinkKeys

LINK_KEYS = LinkKeys("aa", "bb", "cc")
READY_TIMEOUT_S = 5.0
NOT_READY_WAIT_S = 0.3
ALL_ZONES = frozenset(range(1, 21))
ZONE_CONFIGURED = ("zone", "get_configured")
LIGHT_CONFIGURED = ("light", "get_configured")
GAVE_UP = "Paged transfer gave up: route=zone.get_configured"
NO_OPEN_REQUEST = "Paged reply with no open request dropped"
RETRYING = "E27 transport failure; retrying route=zone.get_configured"

Message = Mapping[str, Any]
Edit = Callable[[int, int, Message], Sequence[Message]]


class PagedScript:
    """Reply filter that records the blocks requested on one route and edits replies.

    ``edit(block_id, occurrence, reply)`` returns the messages to send for the
    ``occurrence``-th request of ``block_id``.
    """

    def __init__(self, edit: Edit | None = None, route: tuple[str, str] = ZONE_CONFIGURED) -> None:
        self.route = route
        self.edit = edit
        self.blocks: list[int] = []

    def __call__(self, request: Message, reply: Message) -> Sequence[Message]:
        body = request.get(self.route[0])
        block_id = (
            int(body[self.route[1]].get("block_id", 1))
            if isinstance(body, Mapping) and self.route[1] in body
            else None
        )
        if block_id is not None:
            self.blocks.append(block_id)
        edit = self.edit
        if block_id is None or edit is None:
            out: Sequence[Message] = [reply]
        else:
            out = edit(block_id, self.blocks.count(block_id), reply)
        return out

    def transfers(self) -> int:
        return self.blocks.count(1)


class LogGate(logging.Handler):
    """Sets ``seen`` on the loop when a log line containing ``text`` is emitted."""

    def __init__(self, text: str) -> None:
        super().__init__(logging.DEBUG)
        self.text = text
        self.loop = asyncio.get_running_loop()
        self.seen = asyncio.Event()

    def emit(self, record: logging.LogRecord) -> None:
        if self.text in record.getMessage():
            self.loop.call_soon_threadsafe(self.seen.set)


@pytest.fixture
def gate(caplog: pytest.LogCaptureFixture) -> Iterator[Callable[[str], LogGate]]:
    caplog.set_level(logging.DEBUG)
    gates: list[LogGate] = []

    def make(text: str) -> LogGate:
        handler = LogGate(text)
        logging.getLogger().addHandler(handler)
        gates.append(handler)
        return handler

    yield make
    for handler in gates:
        logging.getLogger().removeHandler(handler)


def _panel() -> SimulatedPanel:
    return SimulatedPanel(
        areas={1: SimulatedArea("Area 1")},
        zones={zone_id: SimulatedZone(f"Zone {zone_id}") for zone_id in sorted(ALL_ZONES)},
    )


def _payload(reply: Message, route: tuple[str, str] = ZONE_CONFIGURED) -> dict[str, Any]:
    return dict(reply[route[0]][route[1]])


def _with(reply: Message, route: tuple[str, str] = ZONE_CONFIGURED, **changes: Any) -> Message:
    return {**reply, route[0]: {route[1]: {**_payload(reply, route), **changes}}}


def _without(reply: Message, key: str) -> Message:
    payload = {k: v for k, v in _payload(reply).items() if k != key}
    return {**reply, ZONE_CONFIGURED[0]: {ZONE_CONFIGURED[1]: payload}}


def _on_block(block_id: int, change: Callable[[Message], Message], *, times: int) -> Edit:
    def edit(requested: int, occurrence: int, reply: Message) -> Sequence[Message]:
        return [change(reply) if requested == block_id and occurrence <= times else reply]

    return edit


async def _connect(
    panel: SimulatedPanel,
    script: PagedScript,
    events: list[Event],
    config: ClientConfig | None = None,
) -> Elke27Client:
    panel.set_reply_filter(script)
    client = panel.make_client(config)
    client.subscribe_typed(events.append)
    await client.async_connect("panel.invalid", 2101, LINK_KEYS)
    return client


def _inventory_zones(client: Elke27Client) -> frozenset[int] | None:
    inventory = client.get_snapshot().inventory
    return None if inventory is None else inventory.zones


def _zone_lists(events: list[Event]) -> list[tuple[int, ...]]:
    return [e.configured_ids for e in events if isinstance(e, ZoneConfiguredUpdated)]


def _warnings(caplog: pytest.LogCaptureFixture, text: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and text in r.getMessage()
    ]


async def test_t1_clean_transfer_reads_both_blocks(caplog: pytest.LogCaptureFixture) -> None:
    events: list[Event] = []
    script = PagedScript()
    client = await _connect(_panel(), script, events)

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    assert _inventory_zones(client) == ALL_ZONES
    assert script.blocks == [1, 2]
    assert _zone_lists(events) == [tuple(sorted(ALL_ZONES))]
    assert _warnings(caplog, "Paged") == []
    await client.async_disconnect()


async def test_t2_late_reply_before_resend_is_accepted(gate: Callable[[str], LogGate]) -> None:
    retrying = gate(RETRYING)
    held: list[Message] = []
    resent = asyncio.Event()

    def hold_first(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        keep = block_id == 1 and occurrence == 1
        if keep:
            held.append(reply)
        if block_id == 1 and occurrence == 2:
            resent.set()
        return [] if keep else [reply]

    events: list[Event] = []
    script = PagedScript(hold_first)
    panel = _panel()
    client = await _connect(panel, script, events, ClientConfig(request_timeout_s=0.2))
    await asyncio.wait_for(retrying.seen.wait(), READY_TIMEOUT_S)
    panel.send(held[0])

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    assert _inventory_zones(client) == ALL_ZONES
    resend_wait = asyncio.ensure_future(resent.wait())
    done, _ = await asyncio.wait({resend_wait}, timeout=1.0)
    resend_wait.cancel()
    assert done == set()
    assert script.blocks == [1, 2]
    await client.async_disconnect()


async def test_t3_late_original_after_the_resend_is_dropped(
    gate: Callable[[str], LogGate], caplog: pytest.LogCaptureFixture
) -> None:
    dropped = gate(NO_OPEN_REQUEST)
    held: list[Message] = []

    def hold_first(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        keep = block_id == 1 and occurrence == 1
        if keep:
            held.append(reply)
        return [] if keep else [reply]

    events: list[Event] = []
    script = PagedScript(hold_first)
    panel = _panel()
    client = await _connect(panel, script, events, ClientConfig(request_timeout_s=0.2))
    assert await client.wait_ready(READY_TIMEOUT_S) is True
    lists_at_ready = _zone_lists(events)

    panel.send(held[0])
    await asyncio.wait_for(dropped.seen.wait(), READY_TIMEOUT_S)
    await panel.settled()

    assert script.blocks == [1, 1, 2]
    assert lists_at_ready == [tuple(sorted(ALL_ZONES))]
    assert _zone_lists(events) == lists_at_ready
    assert _inventory_zones(client) == ALL_ZONES
    assert len(_warnings(caplog, NO_OPEN_REQUEST)) == 1
    await client.async_disconnect()


FAULTS: dict[str, Callable[[Message], Message]] = {
    "error_code": lambda reply: _with(reply, error_code=5),
    "block_count_mismatch": lambda reply: _with(reply, block_count=3),
    "domain_root_error": lambda reply: {"seq": reply["seq"], "zone": {"error_code": 5}},
}


@pytest.mark.parametrize("fault", sorted(FAULTS))
async def test_t4_t5_fault_on_block_2_once_restarts_and_completes(
    fault: str, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[Event] = []
    script = PagedScript(_on_block(2, FAULTS[fault], times=1))
    client = await _connect(_panel(), script, events)

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    assert _inventory_zones(client) == ALL_ZONES
    assert script.transfers() == 2
    assert _zone_lists(events) == [tuple(sorted(ALL_ZONES))]
    assert _warnings(caplog, GAVE_UP) == []
    await client.async_disconnect()


@pytest.mark.parametrize("fault", sorted(FAULTS))
async def test_t4_t5_fault_on_block_2_always_gives_up_after_three_transfers(
    fault: str, gate: Callable[[str], LogGate], caplog: pytest.LogCaptureFixture
) -> None:
    gave_up = gate(GAVE_UP)
    events: list[Event] = []
    script = PagedScript(_on_block(2, FAULTS[fault], times=99))
    client = await _connect(_panel(), script, events)
    await asyncio.wait_for(gave_up.seen.wait(), READY_TIMEOUT_S)
    await client.wait_ready(NOT_READY_WAIT_S)

    assert client.ready is False
    assert client.get_snapshot().inventory is None
    assert script.transfers() == 3
    assert _zone_lists(events) == []
    assert len(_warnings(caplog, GAVE_UP)) == 1
    await client.async_disconnect()


async def test_error_block_reaches_the_handler_as_an_api_error() -> None:
    events: list[Event] = []
    script = PagedScript(_on_block(2, FAULTS["error_code"], times=1))
    client = await _connect(_panel(), script, events)

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    assert [(e.error_code, e.scope) for e in events if isinstance(e, ApiError)] == [(5, "zone")]
    await client.async_disconnect()


async def test_t6_duplicate_block_restarts_and_completes(caplog: pytest.LogCaptureFixture) -> None:
    def repeat_block_1(reply: Message) -> Message:
        return _with(reply, zones=list(range(1, 17)), block_id=1)

    events: list[Event] = []
    script = PagedScript(_on_block(2, repeat_block_1, times=1))
    client = await _connect(_panel(), script, events)

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    assert _inventory_zones(client) == ALL_ZONES
    assert script.transfers() == 2
    assert _zone_lists(events) == [tuple(sorted(ALL_ZONES))]
    assert _warnings(caplog, GAVE_UP) == []
    await client.async_disconnect()


MALFORMED: dict[str, Callable[[Message], Message]] = {
    "missing_block_id": lambda reply: _without(reply, "block_id"),
    "missing_block_count": lambda reply: _without(reply, "block_count"),
    "block_id_above_block_count": lambda reply: _with(reply, block_id=3),
    "no_payload": lambda reply: {"seq": reply["seq"], "zone": {"get_configured": None}},
    "invalid_error_code": lambda reply: _with(reply, error_code="5"),
    "no_id_list": lambda reply: _without(reply, "zones"),
    "null_id_list": lambda reply: _with(reply, zones=None),
    "empty_string_id_list": lambda reply: _with(reply, zones=""),
    "mapping_id_list": lambda reply: _with(reply, zones={}),
    "int_id_list": lambda reply: _with(reply, zones=5),
}


@pytest.mark.parametrize("fault", sorted(MALFORMED))
async def test_t7_malformed_block_restarts_and_completes(fault: str) -> None:
    events: list[Event] = []
    script = PagedScript(_on_block(2, MALFORMED[fault], times=1))
    client = await _connect(_panel(), script, events)

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    assert _inventory_zones(client) == ALL_ZONES
    assert script.transfers() == 2
    assert _zone_lists(events) == [tuple(sorted(ALL_ZONES))]
    await client.async_disconnect()


async def test_t8_uncorrelated_reply_after_ready_leaves_the_list_alone(
    gate: Callable[[str], LogGate], caplog: pytest.LogCaptureFixture
) -> None:
    dropped = gate(NO_OPEN_REQUEST)
    events: list[Event] = []
    panel = _panel()
    client = await _connect(panel, PagedScript(), events)
    assert await client.wait_ready(READY_TIMEOUT_S) is True

    panel.send(
        {
            "seq": 4242,
            "zone": {"get_configured": {"zones": [1, 2], "block_id": 1, "block_count": 1}},
        }
    )
    await asyncio.wait_for(dropped.seen.wait(), READY_TIMEOUT_S)
    await panel.settled()

    assert _zone_lists(events) == [tuple(sorted(ALL_ZONES))]
    assert _inventory_zones(client) == ALL_ZONES
    assert len(_warnings(caplog, NO_OPEN_REQUEST)) == 1
    await client.async_disconnect()


async def test_t9_async_execute_returns_the_list_without_touching_handlers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    events: list[Event] = []
    script = PagedScript()
    client = await _connect(_panel(), script, events)
    assert await client.wait_ready(READY_TIMEOUT_S) is True

    result = await client.async_execute("zone_get_configured")

    assert result.ok is True
    assert result.data is not None
    assert result.data["zones"] == sorted(ALL_ZONES)
    assert script.blocks == [1, 2, 1, 2]
    assert _zone_lists(events) == [tuple(sorted(ALL_ZONES))]
    assert _warnings(caplog, "Paged") == []
    await client.async_disconnect()


async def test_t9_zone_get_attribs_with_empty_inventory_loads_the_complete_list(
    gate: Callable[[str], LogGate],
) -> None:
    gave_up = gate(GAVE_UP)
    events: list[Event] = []
    panel = _panel()
    client = await _connect(
        panel, PagedScript(_on_block(2, FAULTS["error_code"], times=99)), events
    )
    await asyncio.wait_for(gave_up.seen.wait(), READY_TIMEOUT_S)
    script = PagedScript()
    panel.set_reply_filter(script)

    first = await client.async_execute("zone_get_attribs", zone_id=20)
    second = await client.async_execute("zone_get_attribs", zone_id=17)

    assert first.ok is True
    assert second.ok is True
    assert script.blocks == [1, 2]
    assert _zone_lists(events) == []
    await client.async_disconnect()


ASYNC_EXECUTE_FAULTS: dict[str, tuple[Callable[[Message], Message], str]] = {
    "missing_block_count": (lambda reply: _without(reply, "block_count"), "missing block_count"),
    "other_block_id": (lambda reply: _with(reply, block_id=1), "block_id mismatch"),
    "missing_block_id": (lambda reply: _without(reply, "block_id"), "block_id mismatch"),
}


@pytest.mark.parametrize("fault", sorted(ASYNC_EXECUTE_FAULTS))
async def test_async_execute_rejects_a_bad_later_block(fault: str) -> None:
    change, message = ASYNC_EXECUTE_FAULTS[fault]
    events: list[Event] = []
    panel = _panel()
    client = await _connect(panel, PagedScript(), events)
    assert await client.wait_ready(READY_TIMEOUT_S) is True
    panel.set_reply_filter(PagedScript(_on_block(2, change, times=1)))

    result = await client.async_execute("zone_get_configured")

    assert result.ok is False
    assert isinstance(result.error, ProtocolError)
    assert message in str(result.error)
    await client.async_disconnect()


async def test_async_execute_rejects_a_block_without_its_zone_list() -> None:
    panel = _panel()
    client = await _connect(panel, PagedScript(), [])
    assert await client.wait_ready(READY_TIMEOUT_S) is True
    panel.set_reply_filter(PagedScript(_on_block(2, lambda r: _without(r, "zones"), times=1)))

    result = await client.async_execute("zone_get_configured")

    assert result.ok is False
    assert isinstance(result.error, ProtocolError)
    assert "block 2 has no zones list" in str(result.error)
    await client.async_disconnect()


AREA_FAULTS: dict[str, object] = {"null": None, "empty_string": "", "mapping": {}, "int": 5}


@pytest.mark.parametrize("fault", ["missing", *sorted(AREA_FAULTS)])
async def test_area_block_without_its_list_restarts_and_completes(fault: str) -> None:
    area_route = ("area", "get_configured")

    def drop_areas(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        payload = _payload(reply, area_route)
        kept = {k: v for k, v in payload.items() if occurrence > 1 or k != "areas"}
        if fault in AREA_FAULTS and occurrence == 1:
            kept["areas"] = AREA_FAULTS[fault]
        return [{**reply, area_route[0]: {area_route[1]: kept}}]

    script = PagedScript(drop_areas, route=area_route)
    client = await _connect(_panel(), script, [])

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    inventory = client.get_snapshot().inventory
    assert inventory is not None
    assert inventory.areas == frozenset({1})
    assert script.transfers() == 2
    await client.async_disconnect()


async def test_lights_under_configured_light_ids_complete_the_inventory() -> None:
    panel = _panel()

    def rename(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        payload = _payload(reply, LIGHT_CONFIGURED)
        ids = list(range(1, 17)) if block_id == 1 else list(range(17, 21))
        payload = {k: v for k, v in payload.items() if k != "lights"}
        payload.update(configured_light_ids=ids, block_id=block_id, block_count=2)
        return [{**reply, LIGHT_CONFIGURED[0]: {LIGHT_CONFIGURED[1]: payload}}]

    client = await _connect(panel, PagedScript(rename, route=LIGHT_CONFIGURED), [])
    assert await client.wait_ready(READY_TIMEOUT_S) is True
    await panel.settled()

    inventory = client.get_snapshot().inventory
    assert inventory is not None
    assert inventory.lights == frozenset(range(1, 21))
    await client.async_disconnect()


async def test_t10_no_reply_to_block_2_gives_up_after_three_transfers(
    gate: Callable[[str], LogGate], caplog: pytest.LogCaptureFixture
) -> None:
    gave_up = gate(GAVE_UP)

    def drop_block_2(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        return [] if block_id == 2 else [reply]

    events: list[Event] = []
    script = PagedScript(drop_block_2)
    client = await _connect(_panel(), script, events, ClientConfig(request_timeout_s=0.05))
    await asyncio.wait_for(gave_up.seen.wait(), 4 * READY_TIMEOUT_S)
    await client.wait_ready(NOT_READY_WAIT_S)

    assert client.ready is False
    assert script.blocks == [1, 2, 2, 2] * 3
    assert _zone_lists(events) == []
    assert len(_warnings(caplog, GAVE_UP)) == 1
    await client.async_disconnect()


def _light_pages(block_count_on_block_2: int) -> Edit:
    def edit(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        lights = list(range(1, 17)) if block_id == 1 else list(range(17, 21))
        count = 2 if block_id == 1 else block_count_on_block_2
        return [_with(reply, LIGHT_CONFIGURED, lights=lights, block_id=block_id, block_count=count)]

    return edit


async def test_t11_light_mismatch_keeps_ready_and_leaves_lights_unknown(
    gate: Callable[[str], LogGate],
) -> None:
    gave_up = gate("Paged transfer gave up: route=light.get_configured")
    events: list[Event] = []
    script = PagedScript(_light_pages(3), route=LIGHT_CONFIGURED)
    client = await _connect(_panel(), script, events)
    await asyncio.wait_for(gave_up.seen.wait(), READY_TIMEOUT_S)

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    inventory = client.get_snapshot().inventory
    assert inventory is not None
    assert inventory.zones == ALL_ZONES
    assert inventory.lights is None
    assert script.transfers() == 3
    await client.async_disconnect()


@pytest.mark.parametrize("list_present", [True, False])
async def test_light_get_attribs_applies_the_merged_list_only_when_present(
    gate: Callable[[str], LogGate], list_present: bool
) -> None:
    gave_up = gate("Paged transfer gave up: route=light.get_configured")
    panel = _panel()
    client = await _connect(
        panel,
        PagedScript(_light_pages(3), route=LIGHT_CONFIGURED),
        [],
        ClientConfig(request_timeout_s=0.2),
    )
    await asyncio.wait_for(gave_up.seen.wait(), READY_TIMEOUT_S)

    def edit(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        payload = _payload(reply, LIGHT_CONFIGURED)
        kept = {k: v for k, v in payload.items() if list_present or k != "lights"}
        return [{**reply, LIGHT_CONFIGURED[0]: {LIGHT_CONFIGURED[1]: kept}}]

    panel.set_reply_filter(PagedScript(edit, route=LIGHT_CONFIGURED))
    await client.async_execute("light_get_attribs", light_id=1)
    panel.set_zone(1, open=True)
    await panel.settled()

    inventory = client.get_snapshot().inventory
    assert inventory is not None
    assert inventory.lights == (frozenset() if list_present else None)
    await client.async_disconnect()


async def test_t11_light_pages_complete_when_consistent() -> None:
    events: list[Event] = []
    panel = _panel()
    script = PagedScript(_light_pages(2), route=LIGHT_CONFIGURED)
    client = await _connect(panel, script, events)

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    await panel.settled()
    inventory = client.get_snapshot().inventory
    assert inventory is not None
    assert inventory.lights == frozenset(range(1, 21))
    await client.async_disconnect()


async def test_t12_authorization_error_on_a_block_is_not_restarted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    events: list[Event] = []
    panel = _panel()
    script = PagedScript(_on_block(2, lambda reply: _with(reply, error_code=11008), times=99))
    client = await _connect(panel, script, events)
    await panel.settled()
    await client.wait_ready(NOT_READY_WAIT_S)

    assert client.ready is False
    assert script.blocks == [1, 2]
    assert [e.scope for e in events if isinstance(e, AuthorizationRequiredEvent)] == ["zone"]
    assert _zone_lists(events) == []
    assert _warnings(caplog, GAVE_UP) == []
    await client.async_disconnect()


async def test_t13_out_of_order_blocks_still_assemble(caplog: pytest.LogCaptureFixture) -> None:
    def block_2_first(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        swap = block_id == 1 and occurrence == 1
        return [_with(reply, zones=list(range(17, 21)), block_id=2) if swap else reply]

    events: list[Event] = []
    script = PagedScript(block_2_first)
    client = await _connect(_panel(), script, events)

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    assert _inventory_zones(client) == ALL_ZONES
    assert script.blocks == [1, 1]
    assert _warnings(caplog, "Paged") == []
    await client.async_disconnect()


async def test_t14_a_new_refresh_gets_a_fresh_restart_budget(
    caplog: pytest.LogCaptureFixture,
) -> None:
    errors_on = {1, 2, 4, 5}

    def error_some(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        return [_with(reply, error_code=5) if block_id == 2 and occurrence in errors_on else reply]

    events: list[Event] = []
    panel = _panel()
    script = PagedScript(error_some)
    client = await _connect(panel, script, events)
    assert await client.wait_ready(READY_TIMEOUT_S) is True

    await client.async_refresh_domain_config("zone")
    await panel.settled()

    assert script.blocks.count(2) == 6
    assert _zone_lists(events)[-1] == tuple(sorted(ALL_ZONES))
    assert len(_zone_lists(events)) == 2
    assert _warnings(caplog, GAVE_UP) == []
    await client.async_disconnect()


def test_simulated_panel_rejects_a_page_size_below_one() -> None:
    with pytest.raises(ValueError, match="configured_page_size must be at least 1"):
        SimulatedPanel(areas={}, zones={}, configured_page_size=0)


USER_CONFIGURED = ("user", "get_configured")
KEYPAD_CONFIGURED = ("keypad", "get_configured")


def _two_pages(route: tuple[str, str], key: str) -> Edit:
    def edit(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        ids = list(range(1, 17)) if block_id == 1 else list(range(17, 21))
        return [_with(reply, route, **{key: ids}, block_id=block_id, block_count=2)]

    return edit


async def _stamped(panel: SimulatedPanel, client: Elke27Client) -> Any:
    await panel.settled()
    inventory = client.get_snapshot().inventory
    assert inventory is not None
    return inventory


async def test_user_list_across_two_blocks_is_stamped_in_the_inventory() -> None:
    panel = _panel()
    script = PagedScript(_two_pages(USER_CONFIGURED, "users"), route=USER_CONFIGURED)
    client = await _connect(panel, script, [])

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    inventory = await _stamped(panel, client)
    assert inventory.users == frozenset(range(1, 21))
    assert inventory.keypads is None
    assert script.blocks == [1, 2]
    await client.async_disconnect()


async def test_stray_last_user_block_does_not_complete_the_list(
    gate: Callable[[str], LogGate], caplog: pytest.LogCaptureFixture
) -> None:
    gave_up = gate("Paged transfer gave up: route=user.get_configured")
    first_page = _two_pages(USER_CONFIGURED, "users")

    def stray_block_2(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        page = first_page(block_id, occurrence, reply)
        return [{**page[0], "seq": 0}] if block_id == 2 else page

    panel = _panel()
    script = PagedScript(stray_block_2, route=USER_CONFIGURED)
    client = await _connect(panel, script, [], ClientConfig(request_timeout_s=0.05))
    await asyncio.wait_for(gave_up.seen.wait(), 4 * READY_TIMEOUT_S)

    assert await client.wait_ready(READY_TIMEOUT_S) is True
    inventory = await _stamped(panel, client)
    assert inventory.users is None
    assert script.transfers() == 3
    assert len(_warnings(caplog, "Paged transfer gave up: route=user.get_configured")) == 1
    assert _warnings(caplog, f"{NO_OPEN_REQUEST}: route=user.get_configured") != []
    await client.async_disconnect()


@pytest.mark.parametrize("list_present", [True, False])
async def test_keypad_get_attribs_applies_the_merged_list_only_when_present(
    list_present: bool,
) -> None:
    panel = _panel()
    client = await _connect(panel, PagedScript(), [], ClientConfig(request_timeout_s=0.2))
    assert await client.wait_ready(READY_TIMEOUT_S) is True
    pages = _two_pages(KEYPAD_CONFIGURED, "keypads")

    def edit(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        page = pages(block_id, occurrence, reply)
        payload = _payload(page[0], KEYPAD_CONFIGURED)
        kept = {k: v for k, v in payload.items() if list_present or k != "keypads"}
        return [{**page[0], KEYPAD_CONFIGURED[0]: {KEYPAD_CONFIGURED[1]: kept}}]

    panel.set_reply_filter(PagedScript(edit, route=KEYPAD_CONFIGURED))
    result = await client.async_execute("keypad_get_attribs", keypad_id=1)

    assert result.ok is False
    assert ("has no keypads list" in str(result.error)) is not list_present
    inventory = await _stamped(panel, client)
    assert inventory.keypads == (frozenset(range(1, 21)) if list_present else None)
    await client.async_disconnect()


async def test_keypad_list_requested_through_the_dispatcher_reads_both_blocks() -> None:
    panel = _panel()
    client = await _connect(panel, PagedScript(), [])
    assert await client.wait_ready(READY_TIMEOUT_S) is True
    script = PagedScript(_two_pages(KEYPAD_CONFIGURED, "keypads"), route=KEYPAD_CONFIGURED)
    panel.set_reply_filter(script)

    assert client.request(KEYPAD_CONFIGURED, block_id=1).ok is True
    inventory = await _stamped(panel, client)

    assert inventory.keypads == frozenset(range(1, 21))
    assert script.blocks == [1, 2]
    await client.async_disconnect()


async def test_keypad_get_attribs_stamps_the_keypads_with_no_other_update() -> None:
    panel = _panel()
    client = await _connect(panel, PagedScript(), [], ClientConfig(request_timeout_s=0.2))
    assert await client.wait_ready(READY_TIMEOUT_S) is True
    before = client.get_snapshot().inventory
    assert before is not None
    assert before.keypads is None

    def one_keypad(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        return [_with(reply, KEYPAD_CONFIGURED, keypads=[1], block_id=1, block_count=1)]

    panel.set_reply_filter(PagedScript(one_keypad, route=KEYPAD_CONFIGURED))
    await client.async_execute("keypad_get_attribs", keypad_id=1)

    inventory = client.get_snapshot().inventory
    assert inventory is not None
    assert inventory.keypads == frozenset({1})
    await client.async_disconnect()


def _record_stamps(client: Elke27Client, attribute: str) -> list[frozenset[int] | None]:
    seen: list[frozenset[int] | None] = []

    def record(_event: Any) -> None:
        inventory = client.get_snapshot().inventory
        seen.append(None if inventory is None else getattr(inventory, attribute))

    client.subscribe(record)
    return seen


async def test_keypad_get_attribs_notifies_subscribers_of_the_stamped_keypads() -> None:
    panel = _panel()
    client = await _connect(panel, PagedScript(), [], ClientConfig(request_timeout_s=0.2))
    assert await client.wait_ready(READY_TIMEOUT_S) is True
    await panel.settled()
    seen = _record_stamps(client, "keypads")

    def one_keypad(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        return [_with(reply, KEYPAD_CONFIGURED, keypads=[1], block_id=1, block_count=1)]

    panel.set_reply_filter(PagedScript(one_keypad, route=KEYPAD_CONFIGURED))
    await client.async_execute("keypad_get_attribs", keypad_id=1)

    assert frozenset({1}) in seen
    await client.async_disconnect()


async def test_user_list_completing_after_ready_is_stamped_and_notified() -> None:
    def refuse_then_list(block_id: int, occurrence: int, reply: Message) -> Sequence[Message]:
        if occurrence == 1:
            return [_with(reply, USER_CONFIGURED, error_code=11008)]
        return [_with(reply, USER_CONFIGURED, users=[1, 2], block_id=1, block_count=1)]

    panel = _panel()
    client = await _connect(panel, PagedScript(refuse_then_list, route=USER_CONFIGURED), [])
    assert await client.wait_ready(READY_TIMEOUT_S) is True
    await panel.settled()
    before = client.get_snapshot().inventory
    assert before is not None
    assert before.users is None
    seen = _record_stamps(client, "users")

    assert client.request(USER_CONFIGURED, block_id=1).ok is True
    inventory = await _stamped(panel, client)

    assert inventory.users == frozenset({1, 2})
    assert frozenset({1, 2}) in seen
    await client.async_disconnect()
