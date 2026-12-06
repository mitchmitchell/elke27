"""A panel session that answers the client's bootstrap traffic from fixed configured id sets."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest

from elke27_lib import session_thread as session_mod
from elke27_lib.client import Elke27Client
from elke27_lib.const import E27ErrorCode
from elke27_lib.types import Elke27Event, LinkKeys
from test.helpers.fake_panel_replies import synthetic_success_reply
from test.helpers.fake_session import FakePanelSession

DOMAIN_KEYS: Mapping[str, str] = {
    "area": "areas",
    "zone": "zones",
    "output": "outputs",
    "light": "lights",
    "barrier": "barriers",
    "lock": "locks",
    "tstat": "tstats",
}
TABLE_ELEMENTS = 64
GATE_TIMEOUT_S = 10.0


def _command(sent: Mapping[str, Any]) -> tuple[str, str, Mapping[str, Any]] | None:
    for domain, body in sent.items():
        if domain in {"seq", "session_id"} or not isinstance(body, Mapping):
            continue
        for name, payload in body.items():
            return domain, name, payload if isinstance(payload, Mapping) else {}
    return None


class InventoryPanelSession(FakePanelSession):
    """Replies to each outbound request on the loop, so the client bootstraps by itself."""

    def __init__(self, cfg: Any, client_identity: Any, link_key_hex: str) -> None:
        super().__init__(cfg, client_identity, link_key_hex)
        self.ids: dict[str, list[int]] = {domain: [] for domain in DOMAIN_KEYS}
        self.block_count: dict[str, int] = {}
        self.refuse_configured: set[str] = set()
        self.withhold_block: Callable[[str, int], bool] | None = None
        self.withheld = asyncio.Event()

    def send_json(
        self,
        obj: Mapping[str, Any],
        *args: object,
        on_sent: Callable[[float], None] | None = None,
        **kwargs: object,
    ) -> None:
        super().send_json(obj, *args, on_sent=on_sent, **kwargs)
        reply = self._reply(obj)
        if reply is not None:
            self.push(reply)

    def push(self, msg: Mapping[str, Any]) -> None:
        """Hand ``msg`` to the kernel on the next loop turn, as the receive path would."""
        asyncio.get_running_loop().call_soon(self._deliver_now, msg)

    def _deliver_now(self, msg: Mapping[str, Any]) -> None:
        assert self.on_message is not None
        self.on_message(msg)

    def _configured_reply(
        self, seq: int, domain: str, payload: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        if domain in self.refuse_configured:
            return {
                "seq": seq,
                domain: {"get_configured": {"error_code": E27ErrorCode.ELKERR_UNRECOGNIZED_CMD}},
            }
        count = max(1, self.block_count.get(domain, 1))
        block = payload.get("block_id")
        block_id = block if isinstance(block, int) else 1
        if self.withhold_block is not None and self.withhold_block(domain, block_id):
            self.withheld.set()
            return None
        return {
            "seq": seq,
            domain: {
                "get_configured": {
                    "error_code": E27ErrorCode.ELKERR_NONE,
                    "block_id": block_id,
                    "block_count": count,
                    DOMAIN_KEYS[domain]: sorted(self.ids[domain])[block_id - 1 :: count],
                }
            },
        }

    def _reply(self, sent: Mapping[str, Any]) -> dict[str, Any] | None:
        parsed = _command(sent)
        seq = sent.get("seq")
        if parsed is None or not isinstance(seq, int):
            return None
        domain, command, payload = parsed
        if command == "get_table_info":
            reply = dict(synthetic_success_reply(dict(sent)))
            reply[domain] = {command: {**reply[domain][command], "table_elements": TABLE_ELEMENTS}}
            return reply
        if command == "get_configured" and domain in DOMAIN_KEYS:
            return self._configured_reply(seq, domain, payload)
        if command == "get_status" and domain in DOMAIN_KEYS:
            body: dict[str, Any] = {
                f"{domain}_id": payload.get(f"{domain}_id", 1),
                "error_code": E27ErrorCode.ELKERR_NONE,
            }
            if domain == "output":
                body["status"] = "OFF"
            return {"seq": seq, domain: {"get_status": body}}
        try:
            return dict(synthetic_success_reply(dict(sent)))
        except ValueError:
            return {"seq": seq, domain: {command: {"error_code": E27ErrorCode.ELKERR_NONE}}}


async def connect_inventory_panel(
    monkeypatch: pytest.MonkeyPatch,
    client: Elke27Client,
    ids: Mapping[str, Sequence[int]],
    *,
    block_count: Mapping[str, int] | None = None,
    refuse_configured: Sequence[str] = (),
    withhold_block: Callable[[str, int], bool] | None = None,
) -> InventoryPanelSession:
    """Connect ``client`` to a panel that configures exactly ``ids``; it starts bootstrapping."""
    FakePanelSession.instances.clear()

    def _make(cfg: Any, client_identity: Any, link_key_hex: str) -> InventoryPanelSession:
        session = InventoryPanelSession(cfg, client_identity, link_key_hex)
        session.ids = {domain: list(ids.get(domain, ())) for domain in DOMAIN_KEYS}
        session.block_count = dict(block_count or {})
        session.refuse_configured = set(refuse_configured)
        session.withhold_block = withhold_block
        return session

    monkeypatch.setattr(session_mod, "Session", _make)
    await client.async_connect("panel.invalid", 2101, LinkKeys("aa", "bb", "cc"))
    session = FakePanelSession.instances[-1]
    assert isinstance(session, InventoryPanelSession)
    return session


class EventGate:
    """Opens the first time ``predicate`` holds after any client event; no polling."""

    def __init__(self, client: Elke27Client, predicate: Callable[[], bool]) -> None:
        self._predicate = predicate
        self._opened = asyncio.Event()
        client.subscribe(self._on_event)
        self._check()

    def _on_event(self, _evt: Elke27Event) -> None:
        self._check()

    def _check(self) -> None:
        if self._predicate():
            self._opened.set()

    async def wait(self) -> None:
        await asyncio.wait_for(self._opened.wait(), timeout=GATE_TIMEOUT_S)
