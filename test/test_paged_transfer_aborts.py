"""Paged transfers abort and restart on the paths the client tests do not reach (#236).

The dispatcher tests feed replies straight to a ``Dispatcher``. The kernel tests run
a real ``E27Kernel`` over a scripted session with a test clock, so a command deadline
can pass while a paged block request is queued or waiting to be resent.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

import pytest

from elke27_lib.client import MAX_PAGED_BLOCK_COUNT, Elke27Client
from elke27_lib.dispatcher_loop import (
    DispatchContext,
    Dispatcher,
    PagedBlock,
    PagedBlockError,
    PagedTransferKey,
    PendingRequest,
)
from elke27_lib.handlers.barrier import reconcile_configured_barriers
from elke27_lib.handlers.configured_lists import merge_configured_ids
from elke27_lib.handlers.light import reconcile_configured_lights
from elke27_lib.handlers.lock import reconcile_configured_locks
from elke27_lib.handlers.output import reconcile_configured_outputs
from elke27_lib.handlers.tstat import reconcile_configured_tstats
from elke27_lib.kernel_loop import E27Kernel
from elke27_lib.linking_thread import E27Identity
from elke27_lib.session_thread import Session, SessionConfig, SessionInfo, SessionState
from elke27_lib.states import PanelState
from elke27_lib.types import LinkKeys

PAGED = ("zone", "get_configured")
STATUS = ("zone", "get_status")
KEY = PagedTransferKey(session_id=1, transfer_id=7, route=PAGED)
LINK_KEYS = LinkKeys("aa", "bb", "cc")
WAIT_S = 2.0

Message = Mapping[str, Any]


def _merge(blocks: list[PagedBlock], block_count: int) -> dict[str, Any]:
    zones = [zone for block in blocks for zone in block.payload.get("zones", [])]
    return {"zones": zones, "block_count": block_count}


class PagedRig:
    def __init__(self, *, request_block: bool = True) -> None:
        self.dispatcher = Dispatcher()
        self.handled: list[Message] = []
        self.requested: list[tuple[int, PagedTransferKey]] = []
        self.seq = 0
        self.dispatcher.register(PAGED, self._handle)
        self.dispatcher.register_paged(
            PAGED,
            merge_fn=_merge,
            request_block=self.request if request_block else None,
        )

    def _handle(self, msg: Message, _ctx: DispatchContext) -> bool:
        self.handled.append(msg)
        return True

    def request(self, block_id: int, key: PagedTransferKey) -> None:
        self.requested.append((block_id, key))

    def reply(self, body: Message, key: PagedTransferKey = KEY) -> None:
        self.seq += 1
        self.dispatcher.add_pending(PendingRequest(seq=self.seq, expected_route=PAGED, opaque=key))
        self.dispatcher.dispatch({"seq": self.seq, **body}, awaited=True)


def _block(block_id: int, block_count: int, zones: list[int]) -> Message:
    return {
        "zone": {
            "get_configured": {
                "block_id": block_id,
                "block_count": block_count,
                "zones": zones,
                "error_code": 0,
            }
        }
    }


def _messages(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def test_reply_for_a_finished_transfer_is_dropped(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    rig = PagedRig()
    rig.reply(_block(1, 1, [1, 2]))
    rig.reply(_block(1, 1, [3]))

    assert [m["zone"]["get_configured"]["zones"] for m in rig.handled] == [[1, 2]]
    assert any("finished transfer dropped" in m for m in _messages(caplog, logging.DEBUG))


@pytest.mark.parametrize(
    ("body", "restarted"),
    [
        ({"zone": {"error_code": 7}}, True),
        ({"zone": {"error_code": 0, "get_configured": {"error_code": 7}}}, True),
        ({"error_code": 7}, True),
        ({"error_code": 11008}, False),
        ({"zone": {"error_code": 0, "get_configured": {"error_code": 11008}}}, False),
        ({"error_code": 7, "zone": {"other": {}}}, True),
        (
            {"zone": {"error_code": 11008, "get_configured": {"block_id": 1, "block_count": 1}}},
            False,
        ),
    ],
    ids=[
        "domain_root",
        "inner_payload",
        "message_root",
        "auth_message_root",
        "auth_under_zero_domain_root",
        "message_root_beside_domain",
        "auth_domain_root_beside_block",
    ],
)
def test_error_reply_off_the_paged_route_aborts_on_the_first_non_zero_code(
    body: Message, restarted: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rig = PagedRig()

    rig.reply(body)

    code = 11008 if not restarted else 7
    assert rig.requested == ([(1, replace(KEY, restart=1))] if restarted else [])
    assert rig.handled == []
    assert any(f"reason=error_code={code}" in r.getMessage() for r in caplog.records)


def test_reply_off_the_paged_route_without_an_error_aborts_unhandled() -> None:
    rig = PagedRig()
    seen: list[Message] = []
    rig.dispatcher.register_domain("zone", lambda msg, _ctx: seen.append(msg) or True)

    rig.reply({"zone": {"other": {"error_code": 0}}})
    rig.reply({"zone": {"other": {"error_code": 0}}})

    assert rig.requested == [(1, replace(KEY, restart=1))]
    assert seen == []


def test_block_requests_that_keep_failing_give_up_with_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = PagedRig()
    attempts: list[tuple[int, PagedTransferKey]] = []

    def refuse(block_id: int, key: PagedTransferKey) -> None:
        attempts.append((block_id, key))
        raise RuntimeError("link down")

    rig.dispatcher.register_paged(PAGED, merge_fn=_merge, request_block=refuse)

    rig.reply(_block(1, 2, [1]))

    assert rig.handled == []
    assert attempts == [
        (2, KEY),
        (1, replace(KEY, restart=1)),
        (1, replace(KEY, restart=2)),
    ]
    assert [m for m in _messages(caplog, logging.WARNING) if "gave up" in m] == [
        "Paged transfer gave up: route=zone.get_configured reason=request for block 1 failed"
        " restarts=2"
    ]


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"block_id": 0, "block_count": 2, "zones": []}, "missing or invalid block_id"),
        ({"block_id": 1, "block_count": 0, "zones": []}, "missing or invalid block_count"),
        ({"block_id": 3, "block_count": 2, "zones": []}, "block_id 3 above block_count 2"),
        (1, "reply has no payload"),
        ({"block_id": 1, "block_count": 1, "error_code": "5"}, "invalid error_code"),
        (
            {"block_id": 1, "block_count": 257, "zones": []},
            "block_count 257 exceeds the limit of 256",
        ),
        (
            {"block_id": 1, "block_count": 10**6, "zones": []},
            "block_count 1000000 exceeds the limit of 256",
        ),
    ],
    ids=[
        "block_id_zero",
        "block_count_zero",
        "block_id_above_count",
        "not_a_mapping",
        "str_code",
        "block_count_one_above_cap",
        "block_count_huge",
    ],
)
def test_malformed_block_aborts_and_restarts(
    payload: object, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    rig = PagedRig()

    rig.reply({"zone": {"get_configured": payload}})

    assert rig.handled == []
    assert rig.requested == [(1, replace(KEY, restart=1))]
    assert any(reason in m for m in _messages(caplog, logging.INFO))


@pytest.mark.parametrize(("code", "restarted"), [(5, True), (11008, False)])
def test_error_block_aborts_and_reaches_the_handler(code: int, restarted: bool) -> None:
    rig = PagedRig()

    rig.reply({"zone": {"get_configured": {"block_id": 1, "block_count": 2, "error_code": code}}})

    assert len(rig.handled) == 1
    assert rig.requested == ([(1, replace(KEY, restart=1))] if restarted else [])


@pytest.mark.parametrize(
    "second",
    [_block(1, 2, [3]), _block(2, 3, [3])],
    ids=["duplicate", "block_count_mismatch"],
)
def test_inconsistent_second_block_aborts_and_restarts(second: Message) -> None:
    rig = PagedRig()

    rig.reply(_block(1, 2, [1, 2]))
    rig.reply(second)

    assert rig.handled == []
    assert rig.requested == [(2, KEY), (1, replace(KEY, restart=1))]


def test_block_count_at_the_cap_assembles_every_block() -> None:
    rig = PagedRig()

    for block_id in range(1, MAX_PAGED_BLOCK_COUNT + 1):
        rig.reply(_block(block_id, MAX_PAGED_BLOCK_COUNT, [block_id]))

    assert MAX_PAGED_BLOCK_COUNT == 256
    assert rig.requested == [(block_id, KEY) for block_id in range(2, 257)]
    assert [m["zone"]["get_configured"] for m in rig.handled] == [
        {"zones": list(range(1, 257)), "block_count": 256}
    ]


def test_block_count_above_the_cap_gives_up_after_its_restarts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = PagedRig()

    rig.reply(_block(1, 257, [1]))
    rig.reply(_block(1, 257, [1]), key=replace(KEY, restart=1))
    rig.reply(_block(1, 257, [1]), key=replace(KEY, restart=2))

    assert rig.handled == []
    assert rig.requested == [(1, replace(KEY, restart=1)), (1, replace(KEY, restart=2))]
    assert [m for m in _messages(caplog, logging.WARNING) if "gave up" in m] == [
        "Paged transfer gave up: route=zone.get_configured"
        " reason=block_count 257 exceeds the limit of 256 restarts=2"
    ]


def test_out_of_order_blocks_request_only_the_missing_one_and_assemble() -> None:
    rig = PagedRig()

    rig.reply(_block(2, 2, [3]))
    rig.reply(_block(1, 2, [1, 2]))

    assert rig.requested == [(1, KEY)]
    assert [m["zone"]["get_configured"]["zones"] for m in rig.handled] == [[1, 2, 3]]


def test_block_without_its_id_list_aborts_and_restarts() -> None:
    rig = PagedRig()
    rig.dispatcher.register_paged(
        PAGED,
        merge_fn=lambda blocks, count: merge_configured_ids(blocks, count, "output"),
        request_block=rig.request,
    )

    rig.reply({"zone": {"get_configured": {"block_id": 1, "block_count": 2, "outputs": [1]}}})
    rig.reply({"zone": {"get_configured": {"block_id": 2, "block_count": 2, "error_code": 0}}})

    assert rig.handled == []
    assert rig.requested == [(2, KEY), (1, replace(KEY, restart=1))]


def test_merge_configured_ids_accepts_empty_lists_and_every_key() -> None:
    blocks = [
        PagedBlock(block_id=1, payload={"lights": [3, 1]}),
        PagedBlock(block_id=2, payload={"configured_light_ids": [2, 0, "x"]}),
        PagedBlock(block_id=3, payload={"light_ids": []}),
    ]

    assert merge_configured_ids(blocks, 3, "light") == {"lights": [1, 2, 3], "block_count": 3}


def test_merge_configured_ids_rejects_a_block_without_a_list() -> None:
    blocks = [
        PagedBlock(block_id=1, payload={"locks": [1]}),
        PagedBlock(block_id=2, payload={"locks": None}),
    ]

    with pytest.raises(PagedBlockError, match="block 2 has no locks list"):
        merge_configured_ids(blocks, 2, "lock")


RECONCILERS: dict[str, Callable[..., tuple[int, ...]]] = {
    "outputs": reconcile_configured_outputs,
    "lights": reconcile_configured_lights,
    "barriers": reconcile_configured_barriers,
    "locks": reconcile_configured_locks,
    "tstats": reconcile_configured_tstats,
}


@pytest.mark.parametrize("plural", sorted(RECONCILERS))
def test_reconcile_without_a_list_leaves_the_inventory_unknown(plural: str) -> None:
    state = PanelState()

    ids = RECONCILERS[plural](state, {"block_count": 1, "error_code": 0}, now=1.0)

    assert ids == ()
    assert getattr(state.inventory, f"configured_{plural}") == set()
    assert getattr(state.inventory, f"configured_{plural}_complete") is False


@pytest.mark.parametrize("plural", sorted(RECONCILERS))
def test_reconcile_with_an_empty_list_marks_the_inventory_complete(plural: str) -> None:
    state = PanelState()

    ids = RECONCILERS[plural](state, {plural: [], "block_count": 1}, now=1.0)

    assert ids == ()
    assert getattr(state.inventory, f"configured_{plural}_complete") is True


def test_failed_request_for_a_finished_transfer_is_ignored() -> None:
    rig = PagedRig()
    rig.reply(_block(1, 1, [1]))

    rig.dispatcher.fail_paged_request(KEY)

    assert rig.requested == []
    assert len(rig.handled) == 1


def test_finished_transfers_are_remembered_up_to_a_bound() -> None:
    rig = PagedRig()
    keys = [PagedTransferKey(session_id=1, transfer_id=n, route=PAGED) for n in range(65)]
    for key in keys:
        rig.reply(_block(1, 1, [1]), key)

    rig.reply(_block(1, 1, [2]), keys[0])
    rig.reply(_block(1, 1, [3]), keys[-1])

    assert len(rig.handled) == 66
    assert rig.handled[-1]["zone"]["get_configured"]["zones"] == [2]


class ScriptedSession(Session):
    def __init__(self, cfg: SessionConfig, client_identity: E27Identity, link_key_hex: str) -> None:
        super().__init__(cfg, client_identity=client_identity, link_key_hex=link_key_hex)
        self.sent: list[Message] = []
        self.fail_sends = 0

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Keep callbacks inline."""

    def connect(self) -> SessionInfo:
        self.info = SessionInfo(session_id=1, session_key_hex="00", session_hmac_hex="00")
        self.state = SessionState.ACTIVE
        return self.info

    def enable_outbound_queue(
        self, *, loop: asyncio.AbstractEventLoop, min_interval_s: float, max_burst: int
    ) -> None:
        """Send at once."""

    def start_auto_receive(self) -> None:
        """Replies arrive through ``reply``."""

    def send_json(
        self,
        obj: dict[str, Any],
        *,
        priority: object = None,
        on_sent: Callable[[float], None] | None = None,
        on_fail: Callable[[BaseException], None] | None = None,
    ) -> None:
        self.sent.append(obj)
        if self.fail_sends > 0 and on_fail is not None:
            self.fail_sends -= 1
            on_fail(RuntimeError("send failed"))
        elif on_sent is not None:
            on_sent(0.0)

    def reply(self, msg: Message) -> None:
        on_message, on_rx = self.on_message, self.on_rx
        assert on_message is not None
        assert on_rx is not None
        on_rx()
        on_message(dict(msg))


class KernelRig:
    def __init__(self) -> None:
        self.clock = 0.0
        self.sessions: list[ScriptedSession] = []
        self.requested: list[tuple[int, PagedTransferKey]] = []
        self.restarted = asyncio.Event()
        self.kernel = E27Kernel(
            now_monotonic=lambda: self.clock,
            features=[],
            request_timeout_s=60.0,
            request_max_backoff_s=0.01,
            outbound_min_interval_s=0.0,
            skip_connect_bootstrap=True,
            session_factory=self._open,
        )
        self.kernel.dispatcher.register_paged(PAGED, merge_fn=_merge, request_block=self._request)

    def _open(self, cfg: SessionConfig, identity: E27Identity, key: str) -> Session:
        session = ScriptedSession(cfg, identity, key)
        self.sessions.append(session)
        return session

    def _request(self, block_id: int, key: PagedTransferKey) -> None:
        self.requested.append((block_id, key))
        self.restarted.set()

    async def connect(self) -> tuple[Elke27Client, ScriptedSession]:
        client = Elke27Client(kernel=self.kernel)
        await client.async_connect("panel.invalid", 2101, LINK_KEYS)
        return client, self.sessions[-1]

    def send_paged(self) -> None:
        self.kernel.send_request_with_seq(
            12,
            "zone",
            "get_configured",
            {"block_id": 2},
            pending=True,
            opaque=KEY,
            expected_route=PAGED,
        )


async def test_paged_request_whose_deadline_passes_in_the_queue_restarts() -> None:
    rig = KernelRig()
    client, session = await rig.connect()
    rig.kernel.send_request_with_seq(
        11,
        "zone",
        "get_status",
        {"zone_id": 1},
        pending=True,
        opaque=None,
        expected_route=STATUS,
    )
    rig.send_paged()
    rig.clock = 1000.0

    session.reply({"seq": 11, "zone": {"get_status": {"zone_id": 1, "error_code": 0}}})

    assert rig.requested == [(1, replace(KEY, restart=1))]
    assert [m["seq"] for m in session.sent] == [11]
    await client.async_disconnect()


async def test_paged_request_whose_deadline_passes_during_backoff_restarts() -> None:
    rig = KernelRig()
    client, session = await rig.connect()
    session.fail_sends = 1

    rig.send_paged()
    rig.clock = 1000.0
    await asyncio.wait_for(rig.restarted.wait(), WAIT_S)

    assert rig.requested == [(1, replace(KEY, restart=1))]
    assert [m["seq"] for m in session.sent] == [12]
    await client.async_disconnect()
