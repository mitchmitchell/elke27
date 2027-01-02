"""
elke27_lib/handlers/user.py

Read-only handlers for the "user" domain.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, cast

from elke27_lib.dispatcher_loop import DispatchContext, PagedBlock
from elke27_lib.events import (
    UNSET_AT,
    UNSET_CLASSIFICATION,
    UNSET_ROUTE,
    UNSET_SEQ,
    UNSET_SESSION_ID,
    ApiError,
    AuthorizationRequiredEvent,
    Event,
    UserConfiguredInventoryReady,
)
from elke27_lib.handlers.configured_lists import configured_ids, merge_configured_ids
from elke27_lib.states import PanelState, UserState

EmitFn = Callable[[Event, DispatchContext], None]
NowFn = Callable[[], float]


def _as_mapping(obj: object) -> Mapping[str, Any] | None:
    if isinstance(obj, Mapping):
        return cast(Mapping[str, Any], obj)
    return None


def _coerce_int(value: object) -> int | None:
    return value if isinstance(value, int) else None


def make_user_get_configured_handler(state: PanelState, emit: EmitFn, now: NowFn):
    """
    Handler for ("user","get_configured").
    """

    def handler_user_get_configured(msg: Mapping[str, Any], ctx: DispatchContext) -> bool:
        user_obj = _as_mapping(msg.get("user"))
        if user_obj is None:
            return False

        payload = _as_mapping(user_obj.get("get_configured"))
        if payload is None:
            return False

        error_code = payload.get("error_code", user_obj.get("error_code"))
        if isinstance(error_code, int) and error_code != 0:
            if error_code == 11008:
                emit(
                    AuthorizationRequiredEvent(
                        kind=AuthorizationRequiredEvent.KIND,
                        at=UNSET_AT,
                        seq=UNSET_SEQ,
                        classification=UNSET_CLASSIFICATION,
                        route=UNSET_ROUTE,
                        session_id=UNSET_SESSION_ID,
                        error_code=error_code,
                        scope="user",
                        entity_id=None,
                        message=None,
                    ),
                    ctx,
                )
                return True
            emit(
                ApiError(
                    kind=ApiError.KIND,
                    at=UNSET_AT,
                    seq=UNSET_SEQ,
                    classification=UNSET_CLASSIFICATION,
                    route=UNSET_ROUTE,
                    session_id=UNSET_SESSION_ID,
                    error_code=error_code,
                    scope="user",
                    entity_id=None,
                    message=None,
                ),
                ctx,
            )
            return True

        reconcile_configured_users(state, payload, now=now())
        emit(
            UserConfiguredInventoryReady(
                kind=UserConfiguredInventoryReady.KIND,
                at=UNSET_AT,
                seq=UNSET_SEQ,
                classification=UNSET_CLASSIFICATION,
                route=UNSET_ROUTE,
                session_id=UNSET_SESSION_ID,
            ),
            ctx,
        )
        return True

    return handler_user_get_configured


def reconcile_configured_users(
    state: PanelState, payload: Mapping[str, Any], *, now: float
) -> tuple[int, ...]:
    """Apply a complete configured user list; a payload without one changes nothing."""
    ids = configured_ids(payload, "user")
    if ids is None:
        return ()
    inv = state.inventory
    inv.configured_users = set(ids)
    inv.configured_users_complete = True
    state.panel.last_message_at = now
    return tuple(ids)


def make_user_configured_merge(_state: PanelState):
    def _merge(blocks: list[PagedBlock], block_count: int) -> Mapping[str, Any]:
        return merge_configured_ids(blocks, block_count, "user")

    return _merge


def make_user_get_attribs_handler(state: PanelState, emit: EmitFn, now: NowFn):
    """
    Handler for ("user","get_attribs").
    """

    def handler_user_get_attribs(msg: Mapping[str, Any], ctx: DispatchContext) -> bool:
        user_obj = _as_mapping(msg.get("user"))
        if user_obj is None:
            return False

        payload = _as_mapping(user_obj.get("get_attribs"))
        if payload is None:
            return False

        error_code = payload.get("error_code", user_obj.get("error_code"))
        if isinstance(error_code, int) and error_code != 0:
            if error_code == 11008:
                emit(
                    AuthorizationRequiredEvent(
                        kind=AuthorizationRequiredEvent.KIND,
                        at=UNSET_AT,
                        seq=UNSET_SEQ,
                        classification=UNSET_CLASSIFICATION,
                        route=UNSET_ROUTE,
                        session_id=UNSET_SESSION_ID,
                        error_code=error_code,
                        scope="user",
                        entity_id=_coerce_int(payload.get("user_id")),
                        message=None,
                    ),
                    ctx,
                )
                return True
            emit(
                ApiError(
                    kind=ApiError.KIND,
                    at=UNSET_AT,
                    seq=UNSET_SEQ,
                    classification=UNSET_CLASSIFICATION,
                    route=UNSET_ROUTE,
                    session_id=UNSET_SESSION_ID,
                    error_code=error_code,
                    scope="user",
                    entity_id=_coerce_int(payload.get("user_id")),
                    message=None,
                ),
                ctx,
            )
            return True

        user_id = payload.get("user_id")
        if not isinstance(user_id, int) or user_id < 1:
            return False

        user = state.get_or_create_user(user_id)
        changed: set[str] = set()
        _apply_user_attribs(user, payload, changed)
        user.last_update_at = now()
        state.panel.last_message_at = user.last_update_at

        return True

    return handler_user_get_attribs


def _normalize_name(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _apply_user_attribs(user: UserState, payload: Mapping[str, Any], changed: set[str]) -> None:
    if "name" in payload:
        name = _normalize_name(payload.get("name"))
        if user.name != name:
            user.name = name
            changed.add("name")
    if "group_id" in payload:
        group_id = payload.get("group_id")
        if isinstance(group_id, int) and user.group_id != group_id:
            user.group_id = group_id
            changed.add("group_id")
    if "enabled" in payload:
        enabled = payload.get("enabled")
        if isinstance(enabled, bool) and user.enabled != enabled:
            user.enabled = enabled
            changed.add("enabled")
    if "pin" in payload:
        # Never store a user's PIN; record only whether one is set.
        pin = payload.get("pin")
        has_pin = (isinstance(pin, int) and not isinstance(pin, bool) and pin > 0) or (
            isinstance(pin, str) and pin.strip() != ""
        )
        if user.has_pin != has_pin:
            user.has_pin = has_pin
            changed.add("has_pin")
    if "flags" in payload:
        flags = payload.get("flags")
        if isinstance(flags, list) and user.flags != flags:
            user.flags = flags
            changed.add("flags")

    for key, value in payload.items():
        if key in {"user_id", "error_code", "name", "group_id", "enabled", "pin", "flags"}:
            continue
        if user.fields.get(key) != value:
            user.fields[key] = value
            changed.add(key)
