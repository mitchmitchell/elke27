"""Configured id lists in paged ``get_configured`` replies (ADR-0013).

One key set per domain, shared by the dispatcher merges in the handlers and the
``async_execute`` merges in the client. Every block must carry its id list; an
empty list is fine.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from elke27_lib.dispatcher_loop import PagedBlock, PagedBlockError

CONFIGURED_LIST_KEYS: Mapping[str, tuple[str, ...]] = {
    "output": ("outputs", "output_ids", "configured_outputs", "configured_output_ids"),
    "light": ("lights", "light_ids", "configured_lights", "configured_light_ids"),
    "barrier": ("barriers", "barrier_ids", "configured_barriers", "configured_barrier_ids"),
    "lock": ("locks", "lock_ids", "configured_locks", "configured_lock_ids"),
    "tstat": ("tstats", "tstat_ids", "configured_tstats", "configured_tstat_ids"),
    "user": ("users", "user_ids", "configured_users", "configured_user_ids"),
    "keypad": ("keypads", "keypad_ids", "configured_keypads", "configured_keypad_ids"),
}


def configured_ids(payload: Mapping[str, Any], domain: str) -> list[int] | None:
    """Sorted unique ids from the first list under the domain's keys, or ``None``."""
    for key in CONFIGURED_LIST_KEYS[domain]:
        value = payload.get(key)
        if isinstance(value, list):
            items = cast(list[object], value)
            return sorted({item for item in items if isinstance(item, int) and item >= 1})
    return None


def merge_configured_ids(
    blocks: list[PagedBlock], block_count: int, domain: str
) -> Mapping[str, Any]:
    """Merge every block's id list; raise ``PagedBlockError`` for a block without one."""
    list_key = CONFIGURED_LIST_KEYS[domain][0]
    merged: set[int] = set()
    for block in blocks:
        ids = configured_ids(block.payload, domain)
        if ids is None:
            raise PagedBlockError(f"block {block.block_id} has no {list_key} list")
        merged.update(ids)
    return {list_key: sorted(merged), "block_count": block_count}
