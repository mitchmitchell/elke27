"""
E27 JSON Dispatcher (Skeleton)

Key points (DDR-0036 aligned):
- Input: msg is a JSON object (dict) emitted by Session.recv_json()/pump_once()/on_message.
- Route extraction is deterministic:
    - domain = the only non-meta root key (meta keys: seq, session_id)
    - name   = if msg[domain] is a dict with exactly one key -> that key
               else fall back to "__root__"/"__empty__"/"__value__" with DispatchError(s)
  NOTE: The inner value under the command key may be a multi-key dict of parameters. That is expected.
- Broadcast vs directed classification is based ONLY on root seq:
    - seq == 0 => BROADCAST
    - seq > 0  => DIRECTED
    - missing  => UNKNOWN (no error; hello/bootstrap often lack root seq)
    - invalid/negative => UNKNOWN + ERR_INVALID_SEQ
- Seq correlation (optional) is seq-first and route-second. Dispatcher does not assume response route == request route.
- No nested-seq heuristics. Hello/bootstrap messages remain routable but not correlatable unless root seq exists.
- Dispatcher never raises for unknown/ambiguous JSON shapes; it only raises for programmer error (non-mapping input).
- Reserved error channel: ("__error__", "<error_code>") and ("__error__", "__all__")
  Error handlers receive an *error envelope message* (not the original msg) so they don't have to re-derive details.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any, cast

RouteKey = tuple[str, str]


class MessageKind(StrEnum):
    UNKNOWN = "UNKNOWN"
    DIRECTED = "DIRECTED"
    BROADCAST = "BROADCAST"


class DispatchSeverity(StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True)
class DispatchError:
    code: str
    message: str
    domain: str | None = None
    name: str | None = None
    keys: tuple[str, ...] = ()
    severity: DispatchSeverity = DispatchSeverity.WARNING


@dataclass(frozen=True)
class PendingRequest:
    """
    Minimal pending request record. Seq correlation is seq-first and route-second.
    Policy (timeouts/retries/backoff) belongs above Dispatcher.
    """

    seq: int
    expected_route: RouteKey | None = None
    created_at: float | None = None
    opaque: Any = None


@dataclass(frozen=True)
class PagedTransferKey:
    """
    Correlation key for paged transfers (ADR-0013).

    ``restart`` counts how many times the transfer a caller started was restarted
    from block 1 after an abort; a restarted transfer gets a new key.
    """

    session_id: int | None
    transfer_id: int
    route: RouteKey
    restart: int = 0


class PagedBlockError(ValueError):
    """A merge rejects a block, for example one without its id list; the transfer aborts."""


@dataclass(frozen=True)
class PagedBlock:
    block_id: int
    payload: Mapping[str, Any]


PagedMergeFn = Callable[[list[PagedBlock], int], Mapping[str, Any]]
PagedRequestBlockFn = Callable[[int, PagedTransferKey], None]


@dataclass(frozen=True)
class PagedRouteSpec:
    merge_fn: PagedMergeFn
    request_block: PagedRequestBlockFn | None
    timeout_s: float


@dataclass
class PagedTransfer:
    key: PagedTransferKey
    total_count: int
    created_at: float
    last_update_at: float
    received_blocks: dict[int, Mapping[str, Any]] = field(default_factory=dict)
    requested_blocks: set[int] = field(default_factory=set)


@dataclass(frozen=True)
class DispatchContext:
    """
    Diagnostics-only context. No policy.
    """

    kind: MessageKind
    seq: int | None
    session_id: int | None
    route: RouteKey
    classification: str  # "BROADCAST" | "RESPONSE" | "UNSOLICITED" | "UNKNOWN"
    response_match: PendingRequest | None = None
    raw_route: RouteKey | None = (
        None  # original route before any error routing (usually same as route)
    )


@dataclass
class DispatchResult:
    route: RouteKey
    kind: MessageKind
    seq: int | None
    session_id: int | None
    classification: str
    response_match: PendingRequest | None = None
    errors: list[DispatchError] = field(default_factory=list)
    handled: bool = False


# Handler signature:
# Return True means "this handler recognized/handled it" (fan-out still continues).
DispatchHandler = Callable[[Mapping[str, Any], DispatchContext], bool]


META_KEYS = ("seq", "session_id")
ERROR_DOMAIN = "__error__"
ERROR_ALL = "__all__"
ERROR_ROOT = "panel_error"

LOG = logging.getLogger(__name__)


# Stable error codes (dispatcher-generated; never extracted from JSON)
ERR_ROOT_EMPTY = "root_empty"
ERR_ROOT_MULTI = "root_multi"
ERR_DOMAIN_EMPTY = "domain_empty"
ERR_DOMAIN_MULTI = "domain_multi"
ERR_UNEXPECTED_VALUE_TYPE = "unexpected_value_type"
ERR_INVALID_SEQ = "invalid_seq"

PAGED_MAX_RESTARTS = 2
MAX_PAGED_BLOCK_COUNT = 256
PAGED_AUTH_ERROR_CODE = 11008
_FINISHED_PAGED_LIMIT = 64


def _block_number(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return None


def _payload_preview(msg: Mapping[str, Any], *, limit: int = 512) -> str:
    try:
        text = json.dumps(msg, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        text = repr(msg)
    if len(text) > limit:
        return f"{text[:limit]}..."
    return text


class Dispatcher:
    """
    Deterministic route extraction + handler fan-out + seq correlation.

    This skeleton intentionally does not implement domain semantics. It only:
    - extracts route
    - classifies broadcast/directed
    - optionally correlates by seq
    - calls registered handlers
    - emits DispatchError notifications
    """

    def __init__(
        self,
        *,
        now: Callable[[], float] = time.monotonic,
        paged_timeout_s: float = 10.0,
    ) -> None:
        self._handlers: dict[RouteKey, list[DispatchHandler]] = {}
        self._pending: dict[int, PendingRequest] = {}
        self._paged_routes: dict[RouteKey, PagedRouteSpec] = {}
        self._paged_transfers: dict[PagedTransferKey, PagedTransfer] = {}
        self._finished_paged: dict[PagedTransferKey, None] = {}
        self._now: Callable[[], float] = now
        self._paged_timeout_s: float = paged_timeout_s

    # --- Registration API ---

    def register(self, route: RouteKey, handler: DispatchHandler) -> None:
        """
        Register a handler for a route.

        Reserved:
        - ("__error__", "<error_code>") for dispatch errors
        - ("__error__", "__all__") catch-all errors
        """
        self._handlers.setdefault(route, []).append(handler)

    def register_domain(self, domain: str, handler: DispatchHandler) -> None:
        """
        Convenience: register a domain-level handler for (domain, "__root__").
        This is where ambiguous domain payloads are routed.
        """
        self.register((domain, "__root__"), handler)

    def register_paged(
        self,
        route: RouteKey,
        *,
        merge_fn: PagedMergeFn,
        request_block: PagedRequestBlockFn | None = None,
        timeout_s: float | None = None,
    ) -> None:
        """
        Register a paged route for ADR-0013 reassembly.

        Handlers for paged routes receive only fully assembled payloads.
        """
        self._paged_routes[route] = PagedRouteSpec(
            merge_fn=merge_fn,
            request_block=request_block,
            timeout_s=timeout_s if timeout_s is not None else self._paged_timeout_s,
        )

    def is_paged(self, route: RouteKey) -> bool:
        return route in self._paged_routes

    def unregister(self, route: RouteKey, handler: DispatchHandler) -> None:
        handlers = self._handlers.get(route)
        if not handlers:
            return
        try:
            handlers.remove(handler)
        except ValueError:
            return
        if not handlers:
            self._handlers.pop(route, None)

    # --- Pending request API (optional) ---

    def add_pending(self, pending: PendingRequest) -> None:
        self._pending[pending.seq] = pending

    def match_pending(self, seq: int, *, pop: bool = True) -> PendingRequest | None:
        """
        Seq correlation is seq-first. The default policy is one-shot (pop=True).
        """
        if pop:
            return self._pending.pop(seq, None)
        return self._pending.get(seq)

    def drop_pending(self, seq: int) -> None:
        self._pending.pop(seq, None)

    def pending_count(self) -> int:
        return len(self._pending)

    # --- Dispatch API ---

    def dispatch(self, msg: Mapping[str, Any], *, awaited: bool = False) -> DispatchResult:
        """
        Dispatch a single inbound message dict.

        Never raises for unknown/ambiguous routing; returns errors in DispatchResult and emits __error__ handlers.
        Raises TypeError only for programmer error (non-mapping input).

        ``awaited`` tells the dispatcher that a caller outside it (``async_execute``)
        is waiting for this seq. A paged reply with no open request is dropped either
        way; ``awaited`` only lowers that log line from WARNING to DEBUG.
        """
        route, route_errors = self._extract_route(msg)
        seq, kind, seq_errors = self._classify_kind(msg)

        errors: list[DispatchError] = []
        errors.extend(route_errors)
        errors.extend(seq_errors)

        # Correlation / classification
        classification = "UNKNOWN"
        response_match: PendingRequest | None = None
        if kind == MessageKind.BROADCAST:
            classification = "BROADCAST"
        elif kind == MessageKind.DIRECTED and seq is not None:
            pending = self.match_pending(seq, pop=True)
            if pending is not None:
                classification = "RESPONSE"
                response_match = pending
            else:
                classification = "UNSOLICITED"
        else:
            classification = "UNKNOWN"

        session_id = self._get_int(msg, "session_id")

        ctx = DispatchContext(
            kind=kind,
            seq=seq,
            session_id=session_id,
            route=route,
            classification=classification,
            response_match=response_match,
            raw_route=route,
        )

        result = DispatchResult(
            route=route,
            kind=kind,
            seq=seq,
            session_id=session_id,
            classification=classification,
            response_match=response_match,
            errors=errors,
            handled=False,
        )

        # Abort stale transfers before handling new traffic.
        self._expire_paged_transfers()

        paged_msg = self._maybe_reassemble_paged(msg, ctx, response_match, awaited=awaited)
        if paged_msg is None:
            # Partial block consumed; no handler dispatch.
            if errors:
                self._emit_errors(ctx, errors, msg=msg)
            result.handled = True
            return result
        msg = paged_msg

        # Normal dispatch fan-out (assembled messages only for paged routes)
        if LOG.isEnabledFor(logging.DEBUG) and ctx.route[0] == "zone":
            LOG.debug(
                "dispatch zone message: route=%s classification=%s seq=%s",
                ctx.route,
                ctx.classification,
                ctx.seq,
            )
        result.handled = self._dispatch_normal(msg, ctx)

        # Emit dispatch errors (after normal routing)
        if errors:
            self._emit_errors(ctx, errors, msg=msg)

        return result

    def _maybe_reassemble_paged(
        self,
        msg: Mapping[str, Any],
        ctx: DispatchContext,
        response_match: PendingRequest | None,
        *,
        awaited: bool,
    ) -> Mapping[str, Any] | None:
        route = ctx.route
        opaque_key = (
            response_match.opaque
            if response_match is not None and isinstance(response_match.opaque, PagedTransferKey)
            else None
        )
        if route not in self._paged_routes:
            if opaque_key is None:
                return msg
            return self._paged_reply_off_route(msg, opaque_key)

        transfer_key = self._paged_transfer_key(route, ctx.session_id, response_match)
        if transfer_key is None:
            LOG.log(
                logging.DEBUG if awaited else logging.WARNING,
                "Paged reply with no open request dropped: route=%s.%s seq=%s",
                route[0],
                route[1],
                ctx.seq,
            )
            return None
        if transfer_key in self._finished_paged:
            LOG.debug(
                "Paged reply for a finished transfer dropped: route=%s.%s seq=%s",
                route[0],
                route[1],
                ctx.seq,
            )
            return None

        payload = self._extract_paged_payload(msg, route)
        if payload is None:
            self._abort_paged(transfer_key, "reply has no payload")
            return None

        error_code = payload.get("error_code")
        if error_code is not None and error_code != 0:
            if isinstance(error_code, int) and not isinstance(error_code, bool):
                self._abort_paged(
                    transfer_key,
                    f"error_code={error_code}",
                    restart=error_code != PAGED_AUTH_ERROR_CODE,
                )
                return msg
            self._abort_paged(transfer_key, "invalid error_code")
            return None

        block_id = _block_number(payload.get("block_id"))
        block_count = _block_number(payload.get("block_count"))
        if block_id is None:
            self._abort_paged(transfer_key, "missing or invalid block_id")
            return None
        if block_count is None:
            self._abort_paged(transfer_key, "missing or invalid block_count")
            return None
        if block_count > MAX_PAGED_BLOCK_COUNT:
            self._abort_paged(
                transfer_key,
                f"block_count {block_count} exceeds the limit of {MAX_PAGED_BLOCK_COUNT}",
            )
            return None
        if block_id > block_count:
            self._abort_paged(transfer_key, f"block_id {block_id} above block_count {block_count}")
            return None

        transfer = self._paged_transfers.get(transfer_key)
        now = self._now()
        if transfer is None:
            transfer = PagedTransfer(
                key=transfer_key,
                total_count=block_count,
                created_at=now,
                last_update_at=now,
            )
            self._paged_transfers[transfer_key] = transfer
        elif transfer.total_count != block_count:
            self._abort_paged(
                transfer_key,
                f"block_count mismatch ({block_count} after {transfer.total_count})",
            )
            return None

        if block_id in transfer.received_blocks:
            self._abort_paged(transfer_key, f"duplicate block_id {block_id}")
            return None

        transfer.received_blocks[block_id] = payload
        transfer.last_update_at = now
        transfer.requested_blocks.add(block_id)

        spec = self._paged_routes[route]
        total_count = block_count
        next_block = next(
            (
                bid
                for bid in range(1, total_count + 1)
                if bid not in transfer.received_blocks and bid not in transfer.requested_blocks
            ),
            None,
        )
        if spec.request_block is not None and next_block is not None:
            if not self._request_block(spec.request_block, next_block, transfer_key):
                self._abort_paged(transfer_key, f"request for block {next_block} failed")
                return None
            transfer.requested_blocks.add(next_block)

        if len(transfer.received_blocks) < total_count:
            return None

        blocks = [
            PagedBlock(block_id=bid, payload=transfer.received_blocks[bid])
            for bid in sorted(transfer.received_blocks.keys())
        ]
        try:
            merged_payload = spec.merge_fn(blocks, total_count)
        except PagedBlockError as exc:
            self._abort_paged(transfer_key, str(exc))
            return None
        assembled = dict(msg)
        assembled[route[0]] = {route[1]: dict(merged_payload)}
        self._paged_transfers.pop(transfer_key, None)
        self._mark_paged_finished(transfer_key)
        return assembled

    def _paged_reply_off_route(
        self, msg: Mapping[str, Any], transfer_key: PagedTransferKey
    ) -> Mapping[str, Any] | None:
        if transfer_key in self._finished_paged:
            return None
        domain, name = transfer_key.route
        domain_obj = msg.get(domain)
        domain_map = cast(Mapping[str, Any], domain_obj) if isinstance(domain_obj, Mapping) else {}
        inner = domain_map.get(name)
        inner_map = cast(Mapping[str, Any], inner) if isinstance(inner, Mapping) else {}
        codes = (domain_map.get("error_code"), inner_map.get("error_code"), msg.get("error_code"))
        error_code = next(
            (
                code
                for code in codes
                if isinstance(code, int) and not isinstance(code, bool) and code
            ),
            None,
        )
        if error_code is not None:
            self._abort_paged(
                transfer_key,
                f"error_code={error_code}",
                restart=error_code != PAGED_AUTH_ERROR_CODE,
            )
            return msg
        self._abort_paged(transfer_key, "reply has no payload")
        return None

    def _request_block(
        self, request_block: PagedRequestBlockFn, block_id: int, transfer_key: PagedTransferKey
    ) -> bool:
        try:
            request_block(block_id, transfer_key)
        except Exception as exc:  # noqa: BLE001 -- preserve broad except handling intentionally
            LOG.warning(
                "Paged request_block failed: route=%s.%s block=%s key=%s error=%s",
                transfer_key.route[0],
                transfer_key.route[1],
                block_id,
                transfer_key,
                exc,
                exc_info=True,
            )
            return False
        return True

    def _abort_paged(
        self, transfer_key: PagedTransferKey, reason: str, *, restart: bool = True
    ) -> None:
        self._paged_transfers.pop(transfer_key, None)
        self._mark_paged_finished(transfer_key)
        domain, name = transfer_key.route
        if not restart:
            LOG.debug("Paged transfer aborted: route=%s.%s reason=%s", domain, name, reason)
            return
        spec = self._paged_routes.get(transfer_key.route)
        request_block = None if spec is None else spec.request_block
        if request_block is None or transfer_key.restart >= PAGED_MAX_RESTARTS:
            LOG.warning(
                "Paged transfer gave up: route=%s.%s reason=%s restarts=%s",
                domain,
                name,
                reason,
                transfer_key.restart,
            )
            return
        LOG.info(
            "Paged transfer aborted, restarting from block 1: route=%s.%s reason=%s",
            domain,
            name,
            reason,
        )
        restarted = replace(transfer_key, restart=transfer_key.restart + 1)
        if not self._request_block(request_block, 1, restarted):
            self._abort_paged(restarted, "request for block 1 failed")

    def _mark_paged_finished(self, transfer_key: PagedTransferKey) -> None:
        self._finished_paged[transfer_key] = None
        while len(self._finished_paged) > _FINISHED_PAGED_LIMIT:
            del self._finished_paged[next(iter(self._finished_paged))]

    def fail_paged_request(self, transfer_key: PagedTransferKey) -> None:
        """
        Abort the transfer of a paged block request that failed for good (ADR-0013).

        Called by the kernel after the request's final transport failure or expired
        deadline. The transfer restarts from block 1 within its restart budget.
        """
        if transfer_key in self._finished_paged:
            return
        self._abort_paged(transfer_key, "block request failed")

    def _paged_transfer_key(
        self,
        route: RouteKey,
        session_id: int | None,
        response_match: PendingRequest | None,
    ) -> PagedTransferKey | None:
        if response_match is not None and isinstance(response_match.opaque, PagedTransferKey):
            return response_match.opaque
        if response_match is not None:
            return PagedTransferKey(
                session_id=session_id, transfer_id=response_match.seq, route=route
            )
        return None

    def _extract_paged_payload(
        self, msg: Mapping[str, Any], route: RouteKey
    ) -> Mapping[str, Any] | None:
        domain, name = route
        domain_obj = msg.get(domain)
        if not isinstance(domain_obj, Mapping):
            return None
        domain_map = cast(Mapping[str, Any], domain_obj)
        payload = domain_map.get(name)
        if not isinstance(payload, Mapping):
            return None
        payload_map = cast(Mapping[str, Any], payload)
        return payload_map

    def _expire_paged_transfers(self) -> None:
        if not self._paged_transfers:
            return
        now = self._now()
        expired: list[PagedTransferKey] = []
        for key, transfer in self._paged_transfers.items():
            spec = self._paged_routes.get(key.route)
            timeout_s = spec.timeout_s if spec is not None else self._paged_timeout_s
            if now - transfer.last_update_at >= timeout_s:
                expired.append(key)
        for key in expired:
            self._paged_transfers.pop(key, None)

    def abort_paged_transfers(self) -> None:
        """
        Abort all in-progress paged transfers (e.g., on disconnect).
        """
        self._paged_transfers.clear()
        self._finished_paged.clear()

    # --- Internal: routing + classification ---

    def _extract_route(self, msg: Mapping[str, Any]) -> tuple[RouteKey, list[DispatchError]]:
        errors: list[DispatchError] = []
        root_non_meta = [k for k in msg if k not in META_KEYS]

        if self._is_root_error_envelope(msg):
            return (ERROR_DOMAIN, ERROR_ROOT), errors

        if len(root_non_meta) == 0:
            errors.append(
                DispatchError(
                    code=ERR_ROOT_EMPTY,
                    message="No domain keys present at root (only meta keys found).",
                    domain="__root__",
                    name="__empty__",
                    keys=tuple(msg.keys()),
                )
            )
            return ("__root__", "__empty__"), errors

        if len(root_non_meta) > 1:
            errors.append(
                DispatchError(
                    code=ERR_ROOT_MULTI,
                    message="Multiple domain keys present at root; cannot determine a single domain.",
                    domain="__root__",
                    name="__multi__",
                    keys=tuple(msg.keys()),  # include meta keys too for full diagnostics
                )
            )
            return ("__root__", "__multi__"), errors

        domain = root_non_meta[0]
        v = msg.get(domain)

        if isinstance(v, Mapping):
            v_map = cast(Mapping[str, Any], v)
            if self._is_domain_root_error(v_map):
                return (domain, "error"), errors

            inner_keys = list(v_map.keys())
            if len(inner_keys) == 0:
                errors.append(
                    DispatchError(
                        code=ERR_DOMAIN_EMPTY,
                        message=f"Domain '{domain}' object is empty; cannot determine message name.",
                        domain=domain,
                        name="__empty__",
                    )
                )
                return (domain, "__empty__"), errors

            if len(inner_keys) == 1:
                # Contract: name is the sole key under the domain object.
                return (domain, inner_keys[0]), errors

            # Multi-key domain object: treat as domain-level payload.
            errors.append(
                DispatchError(
                    code=ERR_DOMAIN_MULTI,
                    message=f"Domain '{domain}' object contains multiple keys; routing to domain-level handler.",
                    domain=domain,
                    name="__root__",
                    keys=tuple(inner_keys),
                )
            )
            return (domain, "__root__"), errors

        errors.append(
            DispatchError(
                code=ERR_UNEXPECTED_VALUE_TYPE,
                message=(
                    f"Domain '{domain}' value is unexpected type '{type(v).__name__}'; "
                    "routing to domain-level handler."
                ),
                domain=domain,
                name="__value__",
            )
        )
        return (domain, "__value__"), errors

    @staticmethod
    def _is_domain_root_error(domain_value: Mapping[str, Any]) -> bool:
        error_code = domain_value.get("error_code")
        if isinstance(error_code, str):
            try:
                error_code = int(error_code)
            except ValueError:
                error_code = None
        if not isinstance(error_code, int):
            return False

        # If there's an obvious command key (non-error key whose value is a mapping), treat it as normal routing.
        for key, value in domain_value.items():
            if key in ("error_code", "error_message", "error_text"):
                continue
            if isinstance(value, Mapping):
                return False

        return True

    @staticmethod
    def _is_root_error_envelope(msg: Mapping[str, Any]) -> bool:
        error_code = msg.get("error_code")
        if isinstance(error_code, str):
            try:
                error_code = int(error_code)
            except ValueError:
                error_code = None
        if not isinstance(error_code, int):
            return False

        error_message = msg.get("error_message") or msg.get("error_text")
        if not isinstance(error_message, str) or not error_message:
            return False

        allowed_keys = {
            "error_code",
            "error_message",
            "error_text",
            "error_detail",
            "error_payload",
            "payload",
            "detail",
        }
        root_non_meta = [k for k in msg if k not in META_KEYS]
        return all(k in allowed_keys for k in root_non_meta)

    def _classify_kind(
        self, msg: Mapping[str, Any]
    ) -> tuple[int | None, MessageKind, list[DispatchError]]:
        errors: list[DispatchError] = []

        # Missing seq is allowed and yields UNKNOWN without error (bootstrap/hello often lack root seq).
        if "seq" not in msg:
            return None, MessageKind.UNKNOWN, errors

        seq_val = msg.get("seq")
        if not isinstance(seq_val, int):
            errors.append(
                DispatchError(
                    code=ERR_INVALID_SEQ,
                    message=f"Invalid seq type '{type(seq_val).__name__}' (expected int).",
                    keys=("seq",),
                )
            )
            return None, MessageKind.UNKNOWN, errors

        if seq_val == 0:
            return 0, MessageKind.BROADCAST, errors
        if seq_val > 0:
            return seq_val, MessageKind.DIRECTED, errors

        # Negative or otherwise invalid values: normalize seq to None to simplify downstream.
        errors.append(
            DispatchError(
                code=ERR_INVALID_SEQ,
                message="Invalid seq value (expected 0 for broadcast or >0 for directed).",
                keys=("seq",),
            )
        )
        return None, MessageKind.UNKNOWN, errors

    @staticmethod
    def _get_int(msg: Mapping[str, Any], key: str) -> int | None:
        v = msg.get(key)
        return v if isinstance(v, int) else None

    # --- Internal: handler fan-out ---

    def _dispatch_normal(self, msg: Mapping[str, Any], ctx: DispatchContext) -> bool:
        """
        Invoke handlers for:
        - exact route (domain,name)
        - domain-level fallback (domain,"__root__") for ambiguous cases
        Fan-out policy: call all handlers; return indicates "handled" but does not stop others.
        """
        domain, name = ctx.route
        handled = False

        # Exact route
        handled |= self._call_handlers((domain, name), msg, ctx)

        # Domain-level fallback for ambiguous routing; avoid double-dispatch when exact is already __root__.
        if name in ("__empty__", "__value__"):
            handled |= self._call_handlers((domain, "__root__"), msg, ctx)

        if name == "__root__":
            # __root__ is itself the domain-level route; no additional call needed.
            pass

        # Optional: root diagnostics handlers for "__root__" errors
        if domain == "__root__" and name in ("__empty__", "__multi__"):
            handled |= self._call_handlers(("__root__", "__root__"), msg, ctx)

        return handled

    def _emit_errors(
        self, ctx: DispatchContext, errors: Iterable[DispatchError], *, msg: Mapping[str, Any]
    ) -> None:
        """
        Emit dispatch errors to:
        - ("__error__", error.code)
        - ("__error__", "__all__")

        Error handlers receive an *error envelope message* that contains the DispatchError details.
        """
        for err in errors:
            err_msg: Mapping[str, Any] = {
                "seq": ctx.seq,
                "session_id": ctx.session_id,
                ERROR_DOMAIN: {
                    err.code: {
                        "message": err.message,
                        "domain": err.domain,
                        "name": err.name,
                        "keys": list(err.keys),
                        "severity": err.severity.value,
                        "payload": _payload_preview(msg),
                    }
                },
            }

            err_ctx = DispatchContext(
                kind=ctx.kind,
                seq=ctx.seq,
                session_id=ctx.session_id,
                route=(ERROR_DOMAIN, err.code),
                classification=ctx.classification,
                response_match=ctx.response_match,
                raw_route=ctx.raw_route,
            )

            # Specific code
            self._call_handlers((ERROR_DOMAIN, err.code), err_msg, err_ctx)

            # Catch-all
            self._call_handlers((ERROR_DOMAIN, ERROR_ALL), err_msg, err_ctx)

    def _call_handlers(self, route: RouteKey, msg: Mapping[str, Any], ctx: DispatchContext) -> bool:
        handlers = self._handlers.get(route)
        if not handlers:
            return False

        handled_any = False
        for h in list(handlers):
            try:
                handled = bool(h(msg, ctx))
            except (AttributeError, KeyError, RuntimeError, TypeError, ValueError) as exc:
                # Contract: handler exceptions do not break dispatcher.
                LOG.warning(
                    "Handler error: route=%s msg_keys=%s error=%s",
                    route,
                    tuple(msg.keys()),
                    exc,
                    exc_info=True,
                )
                handled = False
            handled_any |= handled
        return handled_any
