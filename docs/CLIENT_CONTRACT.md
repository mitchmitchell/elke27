# Elke27Client Contract (Stable During Refactor)

This document defines the stable, immutable public contract for the Elke27 client
API for the duration of the refactor. Home Assistant will consume this verbatim.

Treat the client contract below as immutable. Do not rename methods/properties,
do not add required args, and do not change return types without flagging it as
a breaking change.

## Public Surface (Single Import Path)

- Home Assistant must import only:
  - `from elke27_lib.client import Elke27Client, Result`
- Public names are stable; do not import `elk.py` or other internals.

## Boundary Rules (No Cross-Layer Imports)

- Library: do not import Home Assistant or reference HA types.
- Home Assistant: do not import internal library modules (`session`, `dispatcher`,
  `features`, etc.). Only import the public client object.

## Lifecycle

- `connect(link_keys, *, panel=None, client_identity=Elke27Identity, session_config=None)` establishes the session
  and transitions the client to ready.
- `disconnect()` closes the session cleanly.
- Client construction is non-blocking; feature module loading happens during `connect()` and
  is executed off-loop when called from async contexts (e.g., Home Assistant).
- Discovery returns panel identity (panel_mac/panel_name/panel_serial/panel_host/port/tls_port);
  connect uses client_identity for HELLO.
- Readiness source of truth:
  - Ready = Session ACTIVE AND `panel_info.session_id` present AND `table_info` present.
- `table_info` counts may be placeholders (MISSING) initially; HA must tolerate missing values.
- Actual table_info population is asynchronous and arrives via events/updates.
- `bootstrap_complete_counts` is False until real counts arrive for all core domains.
- Readiness API:
  - Use `is_ready` + `wait_ready(timeout_s=...)` (no separate "ready" event contract).

## Events

- `subscribe(callback, kinds=None)` registers an event callback.
- `unsubscribe(callback)` removes the callback.
- Callbacks receive semantic events only (no raw protocol payloads).
- Every event has:
  - `kind` (string)
  - `domain` (string)
  - Standard stamped header fields (route/seq/session_id) as defined by the event base type.
- Ordering/dispatch:
  - callbacks must not block
  - subscribe/unsubscribe must be safe during dispatch
- Optional event: `bootstrap_counts_ready` when all domain counts are known.
- `ConnectionStateChanged` (`connected`, optional `hello_refused`, …):
  - First handshake fails without a panel refusal: if the connection never came
    up, the library does not emit `ConnectionStateChanged` with
    `connected=False`. Panel HELLO refusal still emits `connected=False` with
    `hello_refused=True`. Callers that treat every disconnect as a lost live link
    avoid a false alarm on failed setup (#80).
  - After a session was connected, loss or clean close still emits
    `connected=False` (`hello_refused` stays false).
  - `err_msg` (optional string) is the message of the exception that ended the
    session, for example `Keepalive timed out` (#149), including a refused
    HELLO. It is `None` on connect, on a deliberate close, when no exception was
    reported, and when the exception's message is empty.
- Raw `DISCONNECTED` event (`Elke27Event`, `event_type=EventType.DISCONNECTED`)
  `data` keys (#154), with the same values as the `ConnectionStateChanged` it comes
  from:
  - `connected`: always `False`.
  - `reason`: the drop reason, for example `closed` for a deliberate close; `None`
    when the session ended without a stated reason.
  - `error_type`: the class name of the exception that ended the session; `None`
    when no exception was reported or on a deliberate close.
  - `err_msg`: that exception's message; `None` when no exception was reported, on
    a deliberate close, or when the message is empty.

## State Snapshots (read-only views)

- `panel_info`
- `table_info`
- `areas`
  - Each area snapshot includes `arm_mode` (current `arm_state`), optional
    `arm_cmd_mode` (last reported `arm_cmd_state`), optional `ee_timer`,
    optional `alarm_zone`, `delay_state` (`DelayStateNone`, `DelayStateEntry`, or
    `DelayStateExit`), `entry_delay` (`True` while armed with non-zero
    `ee_timer` and non-empty `alarm_zone`), and `arming` (`True` during exit
    delay while `arm_state` lags `arm_cmd_state` with non-zero `ee_timer`). Blank
    `ee_timer` means missing, zero, or non-positive; blank `alarm_zone` means
    missing or empty. Entry delay ends on `DISARMED` or populated `alarms`;
    exit delay ends when typed `arm_mode` and `arm_cmd_mode` match (including the
    final armed frame where `ee_timer` may still be `1`); `ee_timer` is not
    cleared on that frame. `arming` can remain true during stay→away command
    changes while `ee_timer` is still reported. Partial status payloads clear exit-delay fields not
    present (except allowed `ee_timer`-only ticks after a complete four-field
    payload: `0 < new <= previous`, ignore late `new > previous`, clear on
    `new == 0`; a restarted timer needs a full status read). Reconnect /
    snapshot reset clears pending exit-delay state. Stay→away changes without a
    full `get_status` show `arming` false; use a fresh full status read before
    skip/entry logic. The undocumented `entry_delay_active` payload key is not
    read (#92). Entry delay behaviour is simulator-proven; hardware entry capture
    is not part of this contract until explicitly verified on TEST.
- `zones`
- `outputs`
- `lights`
- `barriers`
- `locks`
- `thermostats`
- Snapshots return read-only views or dataclasses; do not deep-copy large structures.
- `PanelSnapshot.stale` is `True` when any area or zone could not be confirmed
  after a successful arm or bypass write (`stale_area_ids`, `stale_zone_ids`).
  Treat fields for those ids as unreliable until a successful status read or
  broadcast covering the id clears it. Stale clearing keys off the entity id on
  ``AreaStatusUpdated`` / ``ZoneStatusUpdated`` only (not ``changed_fields``;
  unchanged ``get_status`` replies still emit those events). All stale ids are
  cleared on reconnect.

## Configured Inventory Filtering

- `areas` and `zones` snapshots are filtered to configured ids reported by the panel.
- `outputs`, `lights`, `barriers`, `locks`, and `thermostats` snapshots are filtered to
  `table_info` element counts when known.
- Inventory is populated via paged `get_configured` calls using:
  - Start with `block_id=1`
  - Response includes `block_count`
  - Continue requesting `block_id=2..block_count`
- Domains using this paged configured flow include:
  - `area`
  - `zone`
  - `output`
  - `light`
  - `barrier`
  - `lock`
  - `tstat`
  - `user`
  - `keypad`
- While paging is in progress, snapshots include configured ids known so far (may be empty).
- `PanelSnapshot.inventory` is `None` until READY. READY implies a `PanelInventory`
  built from the configured lists of the current session, stamped in the same
  snapshot that READY makes true (never from the `zones`, `areas` or other maps, which
  also hold ids that were only queried). A disconnect clears it; a new session
  starts at `None`. `areas`, `zones` and `outputs` are always set once it exists.
  `lights`, `barriers`, `locks`, `thermostats`, `users` and `keypads` are `None` until that domain's
  configured list completes, then fixed for the session; `None` means unknown, not
  empty. A partial paged reply never produces an inventory, because READY waits for
  the complete areas, zones and outputs. A mid-session configuration refresh does not
  change ids that are already set: `areas`, `zones` and `outputs` are fixed as of the
  session's READY, and each optional domain as of when its configured list first
  completed (which can be through a mid-session refresh).
- If the panel requires authorization (error_code `11008`), inventory may be unavailable until authenticated.
- Optional events: `area_configured_inventory_ready` / `zone_configured_inventory_ready` signal completion.
- After inventory completes, the library issues per-id `get_attribs` requests to populate `name`.
- Attribute requests are filtered to configured ids (and capped by table_info table_elements when known); toggle via `Elke27Client(filter_attribs_to_configured=...)`.
- `name` fields are trimmed; empty names are normalized to `None`.

## Domain API Coverage (runtime)

The following runtime domains are implemented with a common shape:

- `get_table_info`
- `get_configured`
- `get_attribs`
- `get_status`
- `set_status` (for controllable domains)

Controllable runtime domains currently include:

- `output`
- `light`
- `barrier`
- `lock`
- `tstat`

Barrier status is normalised in `V2BarrierState.is_open`: OPEN -> `True`,
CLOSE/CLOSED -> `False`, STOPPED and any other value -> `None` (raw `status` is
kept). `async_set_barrier` is at-most-once: it is never retried, and a missing
reply raises `Elke27CommandOutcomeUnknownError`. Moving a barrier requires that
the caller has the user's authority to automate it; the library does not add
confirmation or safety checks of its own.

Lock status semantics are panel-defined. For lock control, the
Dealer API command field is `status="ON"` to lock and `status="OFF"` to unlock.

## Arm/Disarm Extended Parameters

The public arm/disarm helpers support two optional flags that are included in
the outbound `area.set_arm_state` payload:

- `auto_stay_cancel: bool = False`
- `exit_delay_cancel: bool = False`

Public methods:

- `async_arm_area(area_id, *, mode, pin, auto_stay_cancel=False, exit_delay_cancel=False)`
- `async_disarm_area(area_id, *, pin, auto_stay_cancel=False, exit_delay_cancel=False)`

After the panel accepts arm/disarm (`area_set_arm_state`) or zone bypass
(`zone_set_status`), the library performs a follow-up status read when the
command reply did not already include confirmed arm/bypass fields, so
`get_snapshot()` is up to date when the helper returns. If that read fails,
or if a reply that already carried confirmed state was not published into
`get_snapshot()` before the command deadline (#147), the command still
succeeds; `async_execute` sets `Result.status_refresh_ok` to `False` and
marks the affected area or zone id stale in the snapshot metadata.

## Commands

- Inventory-driven methods are exposed via `request(route, **kwargs)` and may also have
  explicit helper methods (e.g. `get_zone_status(id)`).
- Commands return `Result[T]`:
  - `Result(ok: bool, data: T | None, error: E27Error | None, status_refresh_ok: bool | None = None)`
  - `status_refresh_ok` is set for `area_set_arm_state` and `zone_set_status`:
    `True` when a follow-up status read succeeded, or when the reply already
    carried confirmed state and was published into `get_snapshot()` before the
    command deadline; `False` when the write succeeded but the follow-up read
    failed or the confirmed reply was not published before the deadline (#147),
    with the area or zone marked stale; `None` for other commands.
- Commands raise typed errors when `Result.unwrap()` is used.

## Errors (typed)

- `AuthorizationRequired`: credentials valid, session established, but operation requires authentication/PIN.
- `InvalidCredentials` / `InvalidLinkKeys`: cannot establish session/bootstrap.
- `InvalidPin`: PIN rejected by the panel during authenticate.
- `MissingContext`: panel/client_identity/session context missing for connect.
- `ConnectionLost`: socket dropped/reset while connected.
- Session loss while a command is pending fails that command immediately (reads
  included); the library does not resend it after reconnect. V2 helpers surface
  this as `Elke27DisconnectedError`.
- `ProtocolError` / `CryptoError`: framing/CRC/crypto/parse failure.
- HELLO rejected by the panel (reply carries `error_code`): checked before the
  session fields are parsed. Link/auth codes (11006 `invalid_id` = client sn not
  linked or link revoked; 11008 `noauth`) raise `Elke27LinkRequiredError` with
  `.panel_error_code` / `.panel_error_message`, are not retried, and should start
  reauth (re-link). Any other code raises `Elke27ProtocolError` naming the code.
  The rejection is logged once at WARNING without a traceback. On the `Result`
  API (`connect()`), a link rejection is returned as `E27HelloLinkRequired` (an
  `E27ProvisioningRequired`, not `AuthorizationRequired`) with the same
  `.panel_error_code` / `.panel_error_message`.
- `Elke27CommandOutcomeUnknownError` (subclass of `Elke27TimeoutError`, `.route =
  (domain, command)`): a write was confirmed sent (a real `on_sent`, not just a woken
  waiter) but no reply arrived before the command deadline. The panel may have applied
  it; re-read the entity. Reads (explicit `elke27_lib.command_kinds.READ_ONLY_ROUTES`)
  and timeouts before the frame was sent stay plain `Elke27TimeoutError`.
- Caller cancellation after a confirmed send: `asyncio.CancelledError` still
  propagates (never replaced), with `Elke27CommandOutcomeUnknownError` as its
  `__cause__`. Cancellation before the send is a plain `CancelledError`.
- Wrong or unauthorized user code (#76): panel error 11037 always raises
  `Elke27CodeRejectedError` (subclass of `Elke27PanelError`, with the same
  `panel_error_code` and `reason`). 11004 and 11008 raise that type only when
  the request included a user code; session auth failures without a code stay
  `Elke27PanelError`. Prefer `isinstance(..., Elke27CodeRejectedError)` over
  matching panel error numbers.

## Command transport retries (#12)

- While the session stays up, the kernel retries transient transport failures
  (reply timeout, send failure, panel busy 11039) within `request_max_retries`.
- After the frame is confirmed sent (`on_sent`), reply-timeout retries are
  allowlisted only: `get_*` read routes and disarm (`area.set_arm_state` with
  `arm_state=DISARMED`). All other commands are at-most-once on reply timeout (no
  resend). Of those, writes fail with `Elke27CommandOutcomeUnknownError`; reads in
  `elke27_lib.command_kinds.READ_ONLY_ROUTES` that are not `get_*` (for example
  `area.num_not_rdy_zones`, `system.file_info`, `system.r_u_alive`,
  `zone.pwr_get_trouble`) fail with plain `Elke27TimeoutError`. Timeouts before the
  frame was sent are always plain `Elke27TimeoutError`, and pre-send transport
  failures use the normal retry policy for every route (see Errors above).
- Panel refusals and session loss are never retried; session loss fails fast for
  every pending command and is not resent after reconnect (`Elke27DisconnectedError`
  on v2 exception paths).

Errors are surfaced via raised exceptions from command helpers or `Result.unwrap()`.
AuthorizationRequired may also be emitted as a semantic event (`AuthorizationRequiredEvent`)
when the panel responds with error_code `11008` for auth-gated calls.

## Threading Model Rules

- Library: no new threads unless already used; if background tasks are required,
  use the existing concurrency model.
- Subscribe callbacks must be invoked from the same dispatch thread/task context
  (or via a queue); do not call Home Assistant APIs.
- Home Assistant: all I/O and library calls are async; never block the event loop.
- Session auto-receive runs on a dedicated thread; after `enable_outbound_queue` binds
  an `asyncio` loop, inbound callbacks are scheduled onto it with
  `asyncio.AbstractEventLoop.call_soon_threadsafe`.
- Dedicated receiver thread fallback is disabled by default; enable
  `SessionConfig.auto_receive_thread_fallback=True` to allow it in non-async contexts.

## Persistence

- The library must not write files or store link keys on disk.
- Persistence is Home Assistant's responsibility.


## async_discover_host
- `async_discover_host(host, timeout)` is a module-level helper, not a client
  method. It must not open, close or alter any session.
- Result: `DiscoveredPanel` with `panel_mac` as 12 uppercase hex (no separators)
  or `None`; the whole result is `None` on timeout, resolution failure or socket
  error. It never raises for network conditions; only invalid arguments raise
  `Elke27InvalidArgument`.


## Testing API

`elke27_lib.testing` is a public module for tests of code built on `Elke27Client`,
such as the Home Assistant integration. It carries the same compatibility promise
as the rest of the public API. It needs no extra dependency and does not import
`pytest`.

- `SimulatedPanel(*, areas=..., zones=..., serial=None, configured_page_size=16)` is an in-process panel. `areas` maps area
  ids to `SimulatedArea(name, arm_state="DISARMED", ready=True, alarm_zone="")`;
  `zones` maps zone ids to `SimulatedZone(name, area_id=1,
  definition="BURG PERIM INST", open=False, bypassed=False)`. Every other domain is
  configured empty. `serial` is reported as `sn` in `control.get_version_info` and
  becomes the snapshot's `panel.serial`; with `None` the panel reports a placeholder
  serial and `panel.serial` stays `None`. The panel reports no MAC; set the MAC
  through discovery.
- `panel.make_client(config=None)` returns a real `Elke27Client`. Its
  `async_connect` reaches this panel whatever host, port and link keys it gets, and
  runs the client's real bootstrap. The client reaches READY with the scripted
  areas and zones.
- The panel answers the bootstrap, `control.authenticate`,
  `area.set_arm_state` and `zone.set_status` with the documented reply fields. Arm
  and bypass commands change the scripted state. Routes outside that set get no
  reply.
- `panel.set_area(area_id, *, arm_state=None, ready=None, alarm_zone=None)` and
  `panel.set_zone(zone_id, *, open=None, bypassed=None)` change the state and push
  one `seq=0` status report to every connected client.
- `panel.drop_link()` drops every connected client's link, as a lost TCP
  connection would. Each client is told before the call returns.
- `get_configured` lists are paged, `configured_page_size` ids per block (at least 1),
  with `block_id` and `block_count` as a real panel sends them. The panel also
  answers `system.r_u_alive`.
- `panel.set_reply_filter(reply_filter)` passes every reply through
  `reply_filter(request, reply)`, which returns the messages to send now: the reply,
  a changed copy, several messages, or none to hold or drop it. `None` removes the
  filter. Status reports are not filtered.
- `panel.send(message)` sends a message unchanged to every connected client, for
  example a reply a filter held back.
- `await panel.settled()` returns once every queued reply and status report has
  been dispatched. It waits on an event, never on a sleep.
- The panel opens no sockets and starts no threads. All state belongs to the
  instance, so panels in one event loop are independent.
