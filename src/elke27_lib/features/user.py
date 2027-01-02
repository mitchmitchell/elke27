"""
elke27_lib/features/user.py

Feature module: user
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from elke27_lib.kernel_loop import E27Kernel

from elke27_lib.dispatcher_loop import PagedTransferKey
from elke27_lib.handlers.user import (
    make_user_configured_merge,
    make_user_get_attribs_handler,
    make_user_get_configured_handler,
)

ROUTE_USER_GET_CONFIGURED = ("user", "get_configured")
ROUTE_USER_GET_ATTRIBS = ("user", "get_attribs")


def register(elk: E27Kernel) -> None:
    def request_configured_block(block_id: int, transfer_key: PagedTransferKey) -> None:
        elk.request(
            ROUTE_USER_GET_CONFIGURED,
            block_id=block_id,
            opaque=transfer_key,
        )

    elk.register_handler(
        ROUTE_USER_GET_CONFIGURED,
        make_user_get_configured_handler(elk.state, elk.emit, elk.now),
    )
    elk.register_handler(
        ROUTE_USER_GET_ATTRIBS,
        make_user_get_attribs_handler(elk.state, elk.emit, elk.now),
    )

    elk.register_paged(
        ROUTE_USER_GET_CONFIGURED,
        merge_fn=make_user_configured_merge(elk.state),
        request_block=request_configured_block,
    )
    elk.register_request(
        ROUTE_USER_GET_CONFIGURED,
        build_user_get_configured_payload,
    )
    elk.register_request(
        ROUTE_USER_GET_ATTRIBS,
        build_user_get_attribs_payload,
    )


def build_user_get_configured_payload(*, block_id: int = 1, **_kwargs: Any) -> dict[str, object]:
    if block_id < 1:
        raise ValueError(
            f"build_user_get_configured_payload: block_id must be int >= 1 (got {block_id!r})"
        )
    return {"block_id": block_id}


def build_user_get_attribs_payload(*, user_id: int, **_kwargs: Any) -> dict[str, object]:
    if user_id < 1:
        raise ValueError(
            f"build_user_get_attribs_payload: user_id must be int >= 1 (got {user_id!r})"
        )
    return {"user_id": user_id}
