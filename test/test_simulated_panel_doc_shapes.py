"""Every reply and status report ``SimulatedPanel`` can send has the documented shape (#229).

Each route the simulator answers is called through the public client, and the
reply must pass ``assert_payload_shape`` and use only field names from the
manifest. The ``set_area`` and ``set_zone`` reports reuse the ``get_status``
replies, so they are checked with those routes.

``control.authenticate`` is not in the manifest, so only ``assert_payload_shape``
checks it. The ``zone.set_status`` and ``area.set_arm_state`` replies carry only the id
and ``error_code``; the new state arrives in a ``seq=0`` ``get_status`` report.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from elke27_lib.testing import SimulatedArea, SimulatedPanel, SimulatedZone
from elke27_lib.types import LinkKeys
from test import protocol_manifest
from test.helpers.payload_validation import assert_payload_shape

READY_TIMEOUT_S = 5.0
NOT_IN_MANIFEST = frozenset({("control", "authenticate")})
EMPTY_DOMAINS = ("output", "light", "barrier", "lock", "tstat")
ROUTES: tuple[tuple[str, str, Mapping[str, Any]], ...] = (
    ("control", "authenticate", {"pin": 1234}),
    ("control", "get_version_info", {}),
    *((domain, "get_table_info", {}) for domain in ("area", "zone", *EMPTY_DOMAINS)),
    *(
        (domain, "get_configured", {"block_id": 1})
        for domain in ("area", "zone", *EMPTY_DOMAINS, "user")
    ),
    ("area", "get_attribs", {"area_id": 1}),
    ("area", "get_status", {"area_id": 1}),
    ("area", "set_arm_state", {"area_id": 1, "arm_state": "ARMED_AWAY", "pin": 1234}),
    ("zone", "get_attribs", {"zone_id": 1}),
    ("zone", "get_defs", {"block_id": 1}),
    ("zone", "get_def_flags", {"definition": "BURG PERIM INST"}),
    ("zone", "get_all_zones_status", {}),
    ("zone", "get_status", {"zone_id": 1}),
    ("zone", "set_status", {"zone_id": 1, "bypassed": True, "pin": 1234}),
)


@pytest.mark.parametrize(
    ("domain", "command", "params"), ROUTES, ids=[f"{d}.{c}" for d, c, _ in ROUTES]
)
@pytest.mark.asyncio
async def test_reply_has_the_documented_shape(
    domain: str, command: str, params: Mapping[str, Any]
) -> None:
    panel = SimulatedPanel(
        areas={1: SimulatedArea("Area 1")}, zones={1: SimulatedZone("Zone 1", open=True)}
    )
    client = panel.make_client()
    await client.async_connect("panel.invalid", 2101, LinkKeys("aa", "bb", "cc"))
    assert await client.wait_ready(READY_TIMEOUT_S)

    result = await client.async_execute(f"{domain}_{command}", **params)

    assert result.ok, result.error
    assert result.data is not None
    assert_payload_shape(f"{domain}_{command}", result.data)
    if (domain, command) not in NOT_IN_MANIFEST:
        documented = protocol_manifest.DOCUMENTED_FIELDS[(domain, command)]
        assert set(result.data) <= documented

    await client.async_disconnect()


@pytest.mark.asyncio
async def test_version_info_with_a_serial_has_the_documented_shape() -> None:
    panel = SimulatedPanel(
        areas={1: SimulatedArea("Area 1")}, zones={1: SimulatedZone("Zone 1")}, serial="E27SN-0042"
    )
    client = panel.make_client()
    await client.async_connect("panel.invalid", 2101, LinkKeys("aa", "bb", "cc"))
    assert await client.wait_ready(READY_TIMEOUT_S)

    result = await client.async_execute("control_get_version_info")

    assert result.ok, result.error
    assert result.data is not None
    assert result.data["sn"] == "E27SN-0042"
    assert_payload_shape("control_get_version_info", result.data)
    assert set(result.data) <= protocol_manifest.DOCUMENTED_FIELDS[("control", "get_version_info")]

    await client.async_disconnect()
