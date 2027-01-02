  Paged Block Count Cap, User and Keypad Inventory (unreleased)

  - Paged ``get_configured`` in the dispatcher (#239): a block whose
    ``block_count`` is above ``MAX_PAGED_BLOCK_COUNT`` (256, the cap
    ``async_execute`` paging already applies) is now a malformed block. It aborts
    the transfer, which restarts from block 1 within the usual budget, instead of
    making the dispatcher track and scan a block range of any size. A
    ``block_count`` of 256 still assembles. ``MAX_PAGED_BLOCK_COUNT`` now lives in
    ``elke27_lib.dispatcher_loop`` and is still importable from
    ``elke27_lib.client``.
  - User and keypad ``get_configured`` (#50): both routes now use the shared
    paged reassembly, like the seven other configured lists. The dispatcher
    requests every block, and a partial, stray or malformed transfer never marks
    the list complete; before, the handlers counted blocks themselves, so a late
    last block could complete a partial list. A block without its ``users`` or
    ``keypads`` list (missing, null or not a list) aborts the transfer, and in
    ``async_execute`` it returns an error instead of an empty list. The
    ``user_get_attribs`` and ``keypad_get_attribs`` calls load an empty inventory
    through the same path as the other domains.
  - ``PanelInventory`` gains ``users`` and ``keypads``. Like ``lights``, each is
    ``None`` until that list completes in the session, then fixed for the session.
    User lists are read during the connect bootstrap; keypad lists are read by
    ``keypad_get_attribs``.
  - ``SimulatedPanel`` answers ``keypad.get_configured`` (no keypads).

  Paged Inventory Completeness (0.8.1, 2026-12-30)

  - Paged ``get_configured`` (#236, Elk-E27 #172): a paged list for areas, zones,
    outputs, lights, barriers, locks or thermostats could be delivered as complete
    with blocks missing, so a zone (for example zone 40) could disappear from the
    inventory until the next full refresh. The dispatcher now follows the amended
    ADR-0013 for all seven routes:

    - Only correlated blocks are reassembled. A paged reply that matches no open
      request is dropped and never reaches a handler. It is logged at WARNING, or
      at DEBUG when it answers a direct ``async_execute`` call. A late reply that
      still matches a pending request for a transfer that has already completed or
      been aborted is dropped at DEBUG; one whose request is already gone is logged
      as an unmatched reply at WARNING.
    - A paged request waiting to be resent after a transport failure keeps its
      correlation, so a late reply to the earlier attempt is accepted and the resend
      is cancelled (ADR-0111 note).
    - A non-zero ``error_code`` (in the payload or at the domain root) aborts the
      transfer and reaches the handler as before. A mismatched or missing
      ``block_count``, a missing or invalid ``block_id``, a ``block_id`` above
      ``block_count``, a duplicate block, a reply with no payload, and a block
      request that finally fails each abort the transfer without reaching a handler.
      Out-of-order blocks still assemble.
    - An aborted transfer restarts from block 1 at most twice per refresh (an
      authorization error, 11008, is never restarted). Restarts log at INFO; when
      the budget runs out one WARNING (``Paged transfer gave up: route=...``) is
      logged and the inventory is left as it was. READY is not reported unless the
      area, zone and output lists complete.
  - ``async_execute`` paging now rejects a later block with a missing
    ``block_count`` or a ``block_id`` other than the one requested. Its raw blocks no
    longer reach the handlers; the ``area``, ``zone``, ``output``, ``light``,
    ``barrier``, ``lock`` and ``tstat`` ``*_get_attribs`` calls load an empty inventory
    by applying the merged list, and only when the list is present.
  - Every block of a paged configured list must carry its id list as a list (an empty
    list is fine). A block whose list is missing, null or not a list (for example
    ``""``, ``{}`` or ``5``) aborts the transfer, for zones, areas and the
    other configured domains alike, on the dispatcher path and in
    ``async_execute``, which returns an error instead of a list that silently lacks
    that block's ids. The output, light, barrier, lock and thermostat merges in the
    client and the handlers now share one key set, so the handlers also accept
    ``configured_light_ids``, ``configured_barrier_ids`` and ``configured_lock_ids``.
  - ``SimulatedPanel`` pages its configured lists (new keyword
    ``configured_page_size``, 16 by default), answers ``system.r_u_alive``, and has
    two new methods for tests: ``set_reply_filter`` and ``send``.

  Testing API, CSM Refresh, Sdist Test Guards (0.8.0, 2026-12-18)

  - Testing API (#229, Elk-E27 #249): new public module ``elke27_lib.testing``
    with ``SimulatedPanel``, an in-process panel with scripted areas and zones.
    ``make_client()`` returns a real ``Elke27Client`` that runs its real bootstrap
    against the panel, with no sockets and no threads. See "Testing API" in
    docs/CLIENT_CONTRACT.md.
  - ``E27Kernel`` and ``Elke27Client`` take a new optional keyword argument,
    ``session_factory``, that builds the session the kernel connects. It is meant
    for ``SimulatedPanel``. With the default (``None``) nothing changes;
    ``Elke27Client`` ignores it when given a ``kernel``.

  - ``Elke27Client.async_refresh_csm`` (#232): returns as soon as the replies to
    its table-info requests have arrived. It used to wait for a CSM-change event,
    which never comes when no CSM changed, so it ran out the full
    ``request_timeout_s`` (5 s by default) and then returned the old snapshot.
    A table CSM that did change is still in the returned snapshot, and a reply
    that never arrives is still bounded by ``request_timeout_s``.
  - ``E27Kernel.request_csm_refresh`` now returns the sequence numbers of the
    table-info requests it sent (a tuple; it returned ``None``).
  - Sdist test guards (#225, #227): the repo-only guard
    ``test_review_tables_only_shrink_against_main`` moved into
    ``test/test_repo_only_guards.py``, which the sdist excludes, so the tests in an
    unpacked sdist no longer need git or the ``main`` branch. A CI job now runs
    pytest from the unpacked sdist.
  - Deprecated ``async_link(timeout_s=...)`` (#216): the deprecated
    ``timeout_s`` keyword stays in 0.8.0 and still works as before. It is now
    scheduled for removal in 0.9.0 (#216), and its ``DeprecationWarning`` says so.

  Link Deadline, Keepalive Miss Budget, Disconnect Reason, Session Inventory (0.7.0, 2026-12-11)

  - Link total deadline (#91): ``async_link`` takes ``total_timeout_s`` for one
    overall budget across TCP connect, discovery nonce, and API_LINK (default 15 s,
    ``DEFAULT_LINK_TOTAL_TIMEOUT_S`` in ``elke27_lib.link_deadline``). Expiry
    raises ``Elke27LinkTimeoutError`` (subclass of ``Elke27TimeoutError``) with
    ``phase`` and ``total_timeout_s``. API_LINK silence no longer maps to
    ``Elke27AuthError``. ``Result``-style ``link()`` silence returns
    ``E27LinkTimeout`` in ``Result.error`` instead of ``InvalidCredentials``.
    ``async_link(timeout_s=...)`` is deprecated (warns once per call; treated as
    the total); it will be removed in 0.8.0 (#216). Passing both timeout keywords
    raises ``Elke27InvalidArgument``.
  - Keepalive miss budget (#149, Elk-E27 #172): after a missed
    ``system.r_u_alive`` probe the kernel sends a second probe immediately and
    disconnects only after 2 consecutive misses. ``SessionConfig``
    ``keepalive_max_missed`` default is now 2 (was 1). Worst-case detection of a
    silent link is about 40 s (30 s idle, then two 5 s timeouts). Why: a
    production capture showed a single late or lost reply on a quiet, healthy link
    dropping the session (``err_msg=Keepalive timed out``, ``rx_age`` 35.08 s,
    ``tx_age`` 5.05 s, one idle interval plus one on-time timeout); each drop
    briefly made entities unavailable. This supersedes the 2026-10-31 decision to
    keep 1 miss; ADR-0013 implementation notes have the full rationale.
  - Keepalive liveness (#149): the kernel's only liveness source is now a
    timestamp taken on the receive thread before the message is handed to the
    bound event loop, so a busy or blocked loop cannot turn a reply that already
    arrived into a miss. Probe scheduling, the rescue of a probe that could not be
    sent in time, timed out or failed, and the silent-command check after a
    command reply timeout all read it; the kernel no longer keeps a second,
    loop-side inbound timestamp. New optional ``Session.on_rx`` hook (called on
    the receiving thread for each decoded inbound message) carries it.
  - Disconnect reason (#149): ``ConnectionStateChanged`` has a new public field
    ``err_msg`` (default ``None``) with the message of the exception that ended
    the session, for example ``Keepalive timed out``; ``None`` when that message
    is empty. A refused HELLO carries it too. The client's
    ``Panel connection lost`` WARNING now ends with ``err_msg=...`` instead of
    leaving only ``reason=None error_type=...``.
  - Raw disconnect event (#154, Elk-E27 #177
    https://github.com/mitchmitchell/Elk-E27/issues/177): the raw
    ``DISCONNECTED`` ``Elke27Event`` now carries ``error_type`` and ``err_msg`` in
    ``data`` next to ``connected`` and ``reason``, with the same values as the
    ``ConnectionStateChanged`` it comes from, so subscribers of the raw event
    stream can show why the link dropped. Ships with #150 and #152.
  - Publication-wait timeout (#147): the reply-publication wait is bounded by the
    command deadline: the per-attempt request timeout (``ClientConfig.request_timeout_s``,
    5 s by default, or the call's ``timeout_s``) times the number of transport attempts
    (3 by default), plus the backoff between attempts (0.5 s + 1 s by default), counted
    from just before the command is sent, which is 16.5 s with the defaults. A follow-up
    status read and the publication wait only get what is left of it. When that
    deadline passes before the reply is published into ``get_snapshot()``:

    - A direct read (``area_get_status``, ``zone_get_status``, or
      ``zone_get_all_zones_status``) returns ``Result(ok=False,
      error=Elke27SnapshotPublicationError)`` with the message "Timed out waiting for
      snapshot publication." and logs a WARNING. 0.6.0 returned ``ok=True`` there, so
      ``get_snapshot()`` could be stale.
    - A reply that is already published when the deadline passes still returns
      ``ok=True``.
    - An ``area_set_arm_state`` or ``zone_set_status`` write whose reply includes
      confirmed status was accepted by the panel, so the timeout is a failed refresh:
      ``Result(ok=True, status_refresh_ok=False)``, a WARNING, and the area or zone
      marked stale. 0.6.0 reported ``status_refresh_ok=True``. A timed-out follow-up
      read after an ack-only write is the same failed refresh.
    - On that failed refresh, ``async_arm_area`` with Away or Stay,
      ``async_disarm_area``, and ``async_set_zone_bypass`` return without raising;
      ``async_arm_area`` with ``ArmMode.ARMED_NIGHT`` raises
      ``Elke27CommandOutcomeUnknownError`` instead of checking Stay Instant against a
      stale snapshot.
    - A disconnect (``Elke27DisconnectedError``) or failed publication
      (``Elke27SnapshotPublicationError``) during the wait on a confirmed write still
      returns ``ok=False``, as in 0.6.0, and the typed helpers raise.

    The authoritative ``status_refresh_ok`` definition is in
    ``docs/CLIENT_CONTRACT.md``.
  - Keepalive probe deadline (#151): a probe's reply deadline now starts when
    the probe is sent, not when it is queued. A probe waiting behind an
    unanswered command no longer expires unsent and counts as a miss; misses
    are counted only for probes the panel was sent. One documented exception:
    a probe that is not written to the socket within 30 s of being queued
    means the transport is wedged, and that check counts as a miss unless
    inbound traffic arrived after the probe was queued. With the default miss
    budget of 2, a wedged transport is disconnected about 60 s after the first
    probe is queued.
  - Public ``KeepaliveStats`` (#151): a probe that misses its send wait, or that
    fails or is cancelled before it is written, is dropped from the outbound
    queue and never sent later. ``probes_sent`` now counts only probes whose write
    the transport confirmed, including one confirmed in the same loop pass as its
    send-wait timeout; it no longer counts probes that were queued but never
    written, so it matches what the panel was sent. A probe failed by a
    disconnect or send error before it is written now consumes its waiter, so
    asyncio does not log "Future exception was never retrieved".
  - Keepalive stats RTT and counters (#95): ``last_round_trip_s`` and
    ``max_round_trip_s`` use the transport-confirmed send instant kept per probe
    ``seq`` until stats are recorded. RTT runs from that send instant to when the
    probe resumes, so a reply handled before the probe resumes can overstate it by
    that scheduling delay. New ``probes_failed``
    (probe never left) and ``probe_timeouts`` (written, reply deadline passed;
    ``rescued`` remains a subset). New ``probe_in_flight``: ``True`` while a
    keepalive probe has started and not yet finished. ``misses`` and
    liveness policy are unchanged.
  - Keepalive probe after a reconnect (#177): ``connect`` and ``close`` now stop
    the keepalive loop and wait for it to finish before going on. A probe that was
    outstanding is cancelled and releases its own transport and pending reply, so
    it adds nothing to ``keepalive_stats`` and a late write confirmation or reply
    from the old link cannot change a newer probe's round-trip time. No probe goes
    out on the old link during a reconnect, and the loop restarts for the new
    session without its first probe waiting behind an old one. The old session
    is torn down before the new handshake starts (#188); if the new handshake
    fails or is cancelled, the kernel stays closed and no keepalive loop resumes.
    Calling ``connect`` or ``close`` from inside the keepalive task raises
    ``KernelError`` before ``connect`` changes anything. ``close`` resets the
    miss count once the loop has stopped. The probe's write wait uses
    ``asyncio.timeout`` instead of ``asyncio.wait_for``, which on Python 3.11 can
    drop a cancellation that arrives just after the write is confirmed; that
    made ``close`` or ``connect`` wait forever. The ``KeepaliveStats`` docstring
    now describes every public field.
  - Write confirmations after a reconnect (#179): a write confirmation now arms
    a reply deadline only for the request that is active. A late confirmation
    from a replaced session's link, or for a request that was already answered,
    no longer cancels the reply deadline of the command that is in flight, so
    that command times out instead of waiting forever.
  - Keepalive tests (#180): the public ``keepalive_link`` harness records each
    delay passed to the keepalive sleep hook and signals when a scheduled
    reply-timeout callback has run. Tests wait on those signals, on the current
    probe's terminal outcome, or on ``E27 keepalive armed`` not being logged
    after a failed reconnect of an already-ended loop, instead of counting
    event-loop yields.
  - Authenticate across a disconnect (#116, #157): a user-initiated
    ``authenticate`` whose reply arrives after the link dropped or the client
    disconnected or closed no longer reports success, re-caches the PIN or marks
    auth failed; it returns ``Elke27DisconnectedError``. A stale reply cannot
    change the PIN that a newer session accepted.
  - Session close during connect (#90, #198): ``Session.close()`` now aborts a
    ``connect()`` that is still in flight. ``connect()`` then raises the new
    ``SessionClosedError`` (in ``elke27_lib.session_thread``, a subclass of
    ``SessionIOError``, so existing ``SessionIOError`` handling still catches it)
    instead of finishing the handshake, and no receiver thread is left behind. A
    later ``connect()`` on the same ``Session`` works. A HELLO socket error without a
    close now tears the session down like a TCP connect failure.
  - One owner per kernel (#186, #188, #187, #193, #196, #197): a reconnect replaces
    the old session through the same teardown as ``close()``, and only the session
    that currently owns the kernel can act on it. Messages, disconnects and send
    failures from a replaced session, including a late or synchronous send failure,
    no longer disconnect or retry the new session. A replaced session that is still
    connected reports one ``connected=False`` (reason ``closed``) before the new
    ``connected=True``; a reconnect after a link drop reports the drop once.
  - Unretrieved reply future (#143, #156): when a command's send raises an
    unexpected exception, its pending reply future is released, so a later
    ``close()`` no longer makes asyncio log "Future exception was never retrieved".
  - Documented-field manifest (#159, #160): generated test data listing documented
    response and broadcast field names per message type, used by the field audit
    tests. It lives under ``test/`` and is not shipped in the wheel or the sdist.
  - Session inventory on the snapshot (#220, Elk-E27 #172
    https://github.com/mitchmitchell/Elk-E27/issues/172):
    ``PanelSnapshot`` has a new field ``inventory`` (default ``None``) holding a
    frozen ``PanelInventory`` (exported from ``elke27_lib``) with the ids the panel
    reported as configured this session: ``areas``, ``zones`` and ``outputs``, plus
    ``lights``, ``barriers``, ``locks`` and ``thermostats``. It is ``None`` until the
    client is READY, is stamped in the same snapshot that READY makes true, and is
    ``None`` again after a disconnect until the next session is READY. It comes from
    the configured lists, not from ``zones`` and the other maps, which also hold ids
    that were only asked about. ``lights``, ``barriers``, ``locks`` and
    ``thermostats`` are ``None`` when that domain's configured list has not completed
    (READY does not wait for them); they join the inventory when it completes and
    are never an empty guess. Once a domain's ids are set, they do not change for the
    rest of the session, so a change to ids already set is seen on the next session.
    Why: an id missing from the panel's configured list (an unused zone) was
    indistinguishable from a dropped link, so its entity stayed ``unavailable`` after
    a reconnect. Additive; nothing existing changes.

  Area Delay, Arm Night Stay Instant, Status Read Publication (0.6.0, 2026-11-17)

  - Entry/exit delay (#92, #141): public ``AreaState`` exposes ``delay_state``
    (``DelayStateNone``, ``DelayStateEntry``, or ``DelayStateExit``) derived from
    documented ``area.get_status`` fields on each snapshot refresh (not a separate
    public entry point). ``entry_delay`` is ``True`` during entry delay; ``arming``
    is ``True`` during exit delay. Remaining seconds follow the panel's five-second
    broadcasts only (no local countdown). The undocumented ``entry_delay_active``
    key is no longer read. Entry delay is simulator-proven only; hardware entry
    testing needs explicit approval before it is claimed in release notes beyond
    that.
  - Being armed no longer clears ``ee_timer`` / ``alarm_zone`` on unrelated
    partial payloads; fields clear only when a payload that touches them omits
    them or sends the wrong type. ``arming`` can stay true across stay→away
    command changes while ``ee_timer`` is still present; partial cmd-only
    payloads that clear ``ee_timer`` still drop ``arming``. When exit delay
    completes, ``ee_timer`` often remains ``1`` on the final armed frame (#141).
  - Arm night (#140, #142): ``ArmMode.ARMED_NIGHT`` sends `area.set_arm_state`
    with `arm_state` ``ARMED_STAY_INST``; panel ``ARMED_STAY_INST`` status maps
    to ``armed_night`` instead of ``armed_stay``.
  - Arm night requires panel application firmware **0.0.5.37 or later** (from
    `control.get_version_info` ``app``, not SSP). Unknown firmware raises
    ``Elke27PanelApplicationFirmwareUnknownError``; firmware below the minimum
    raises ``Elke27NightArmFirmwareTooOldError`` with the message
    "Arm night requires panel application firmware 0.0.5.37 or later."
    ``PanelInfo.application_firmware``
    and per-area ``AreaState.night_arm_supported`` expose capability on the public
    snapshot.
  - Panel rejections on arm night raise ``Elke27PanelError`` (subclass of
    ``Elke27ProtocolError``). Ignored Stay Instant (accepted write, state
    unchanged) raises ``Elke27StayInstantRequiredError`` (subclass of
    ``Elke27Error``). ``async_arm_area`` with ``ArmMode.ARMED_NIGHT`` raises
    ``Elke27CommandOutcomeUnknownError`` when the write succeeded but
    ``status_refresh_ok`` is ``False`` after the follow-up read, or when the area
    is missing from the snapshot after refresh (#142).
  - Status reads (#144), two cases. (a) ``area_get_status``, ``zone_get_status``,
    ``zone_get_all_zones_status``, and arm or bypass writes whose reply already
    includes confirmed status wait until the reply is published into ``get_snapshot()``.
    The wait is bounded by the command deadline: the per-attempt request timeout
    (``ClientConfig.request_timeout_s``, 5 s by default, or the call's ``timeout_s``)
    times the number of transport attempts (3 by default), plus the backoff between
    attempts (0.5 s + 1 s by default), counted from just before the command is sent,
    which is 16.5 s with the defaults. A follow-up status read and the publication wait
    only get what is left of it. When that publication wait fails because the link
    drops or publication fails, ``async_execute`` returns ``Result(ok=False, error=...)``
    with ``Elke27DisconnectedError`` or ``Elke27SnapshotPublicationError``; it does not
    raise those types. If the deadline passes before publication, ``async_execute``
    still returns ``Result(ok=True)`` and logs a WARNING, so ``get_snapshot()`` may be
    stale. Timeout handling changed in 0.7.0 (#147). (b) Ack-only
    ``area_set_arm_state`` or ``zone_set_status`` runs a follow-up ``area_get_status``
    or ``zone_get_status``. Any failure of that
    nested read (including its publication wait) is a failed refresh on the write:
    ``Result(ok=True, status_refresh_ok=False)``, a WARNING, and the area or zone
    marked stale. On that refresh-failed path, only ``async_arm_area`` with
    ``ArmMode.ARMED_NIGHT`` raises ``Elke27CommandOutcomeUnknownError`` (failed
    follow-up or area missing after refresh); ``async_arm_area`` with Away or Stay,
    ``async_disarm_area``, and ``async_set_zone_bypass`` return without raising.
    When the outer ``async_execute`` returns ``ok=False`` (including
    ``Elke27CommandOutcomeUnknownError`` after a confirmed send with no reply),
    public typed helpers such as ``async_arm_area``, ``async_disarm_area``,
    ``async_set_zone_bypass``, ``async_set_output``, ``async_set_barrier``, and
    ``async_refresh_barrier`` raise via their normal ``result.ok`` check.

  Discovery Blocking Import (0.5.1, 2026-11-12)

  Developer note (discovery blocking import, #136) (#137)

  - ``discovery`` eagerly imports ``discovery_socket_thread`` at module load
    instead of ``importlib.import_module`` on the event loop, so Home Assistant
    does not log blocking-call warnings during ``async_discover_host``.
  - ``discovery_socket_thread`` exports ``UDP_IPV4_FAMILY`` and ``UDP_DGRAM``
    for asyncio ``getaddrinfo`` from loop code without importing ``socket``.

  Loop Module Renames, Diagnostics Redaction, Loopcheck (0.5.0)

  - Breaking (#120): internal modules renamed to ``*_loop`` / ``*_thread``.
    Deep imports (for example ``elke27_lib.kernel``) and logger names (for
    example ``"elke27_lib.session"``) must use the new names (``kernel_loop``,
    ``session_thread``, and so on). There are no compatibility shims.
  - Breaking (#121): ``ArmMode``, ``EventType`` and ``E27ErrorCode`` are now
    ``StrEnum``, so ``str()`` and f-strings yield the value (for example
    ``"disarmed"``); a synchronous ``control.authenticate`` called on the kernel
    loop thread now raises ``ProtocolError``.
  - Breaking (#126): ``redact.should_redact`` is now public;
    ``redact_for_diagnostics`` also redacts ``access``, ``lat``, ``long``,
    ``cloud_url``, ``pw``, ``pwd``, ``cloud_pw`` and ``*_pw`` keys
    (``password_required`` is exempt).

  Developer note (all areas disarmed, #109) (#132)

  - ``_all_areas_disarmed`` uses ``arm_mode_from_panel_string`` only; unknown,
    ``ALARM_MEM``, and missing ``arm_state`` never count as disarmed.

  Developer note (log redaction, #110, #112, #128) (#126)

  - Non-raw kernel inbound and outbound debug logs share one rule via
    ``redact.should_redact`` and ``redact_for_diagnostics``.
  - That rule also redacts ``access``, ``lat``, ``long``, ``cloud_url``, ``pw``,
    ``pwd``, ``cloud_pw``, and any key whose lowercase form ends with ``_pw``.
    The exact key ``password_required`` is exempt so boolean flags stay visible.
  - Raw pass-through still omits message and reply bodies in both directions;
    only the one-line outcome summary is logged.
  - The discovery scanner debug line logs ``redact_for_diagnostics(data)``
    instead of the raw UDP reply.

  Developer note (keepalive check, #93) (#125)

  - The keepalive reply ``except Exception`` in ``kernel_loop`` now documents why
    the catch-all is intentional (probe failures must not stop the loop).

  Developer note (encryption / cryptography, #114) (#123)

  - ``encryption_loop`` imports ``cryptography`` directly (required
    dependency); the optional-import fallback and ``default_backend()`` call
    were removed.

  Developer note (local lint / loopcheck, #96, #122)

  - ``devtools/loopcheck.py`` is a stdlib-only AST checker for loop-module
    rules (ELK001-005, ELK101-110). ``python devtools/lint.py`` and ``make lint``
    now run it on ``src``; any ELK finding fails lint like ruff or basedpyright.

  Developer note (HELLO diagnostics redaction, #127) (#129)

  - Pre-HELLO bytes at DEBUG log as ``<bytes:N>`` via ``redact_for_diagnostics``
    instead of raw hex.
  - When the cleartext JSON stream has no ``hello`` object, the DEBUG line and
    ``E27HelloTimeout`` context ``detail`` are built from
    ``redact_for_diagnostics`` on the parsed objects so secrets in pre-HELLO or
    mis-routed JSON are not echoed.

  Developer note (HELLO / session wire log redaction, #130) (#131)

  - The HELLO request DEBUG line logs ``seq`` and the ``hello`` field names only,
    not identity values. Pre-HELLO JSON parse failures log exception type and
    position, not parse input.
  - Session wire-log DEBUG lines for framed TX and deframed RX ciphertext log
    length only (no hex dumps or frame bytes).

  Developer note (deep imports / logging, #120)

  - Internal protocol modules were renamed to ``*_loop.py`` (asyncio loop
    side) and ``*_thread.py`` (blocking worker-thread I/O). Code that used
    deep imports (``elke27_lib.kernel``, etc.) or
    ``logging.getLogger("elke27_lib.<name>")`` must use the new module names
    (``kernel_loop``, ``session_thread``, and so on).

  Developer note (loop module fixes, #121)

  - ``ArmMode``, ``EventType`` and ``E27ErrorCode`` are ``StrEnum``; ``str()``
    and f-strings yield the enum value string, not the member name.
  - Synchronous ``control.authenticate`` on the kernel's bound asyncio loop
    thread raises ``ProtocolError`` so inbound dispatch is not blocked.
  - New ``Elke27Client.bind_kernel_loop_thread_for_tests`` records the kernel
    loop on the current thread for offline tests.
  - Auto-receive session callbacks are dispatched on the kernel loop via
    ``call_soon_threadsafe``.
  - ``Session.close()`` on the bound loop no longer joins the receive thread;
    stale receive-join helpers are generation-bound so reconnect cannot clear a
    new receiver.
  - Discovery ``async_scan`` runs UDP socket work in ``asyncio.to_thread`` so
    the asyncio loop is not blocked.

  Developer note (disarmed-gate execute tests, #133) (#134)

  - Test-only: tightened offline coverage for the installer disarmed permission
    gate via ``async_raw_request`` (parametrized blocked ``arm_state`` cases,
    installer send assertion on the allows path).

  Arm Modes, Area Troubles, Triggered Alarms, Keepalive Stats (0.4.0)

  - Breaking (#102): ``AreaState.trouble`` is removed. Read the documented
    ``troubles`` string from the new ``AreaState.trouble_status`` instead.
  - Breaking (#100): vacation now counts as armed. ``ARMED_VACATION`` maps to
    the new ``ArmMode.ARMED_VACATION`` instead of ``None``, so integrations
    that treated ``None`` as disarmed now see the area as armed.
  - Triggered alarms (#98): ``AreaState.alarm_active`` is now set from the
    ``alarms`` and ``alrm_snd`` fields of ``area.get_status`` (stored on the
    new ``AreaState.alarms`` and ``AreaState.alrm_snd``), so an armed area in
    alarm reports triggered. ``FIRE TROUBLE`` and ``CO TROUBLE`` are
    supervisory troubles and do not set it. The legacy ``alarm_state`` field
    is still read when ``alarms``/``alrm_snd`` do not indicate an alarm;
    legacy ``"none"`` or empty there no longer counts as active. The
    ``alarms`` string is not special-cased (``alarms="none"`` still sets
    active). ``alarm_active`` clears when the panel reports no alarm.
  - Docs (#108): private reference pointers in ``PERMISSIONS.md`` and
    ``ADR-0107`` are replaced with the generic name.

  - Arm state mapping (#100, S1): ``arm_state`` strings are matched exactly
    against the documented ``area_get_status`` values. ``ARMED_VACATION`` is the
    new ``ArmMode.ARMED_VACATION`` (it was ``None``, which HA showed as
    disarmed); ``ARMED_STAY_INST`` is ``ARMED_STAY``. ``ALARM_MEM`` is not an arm
    mode and gives ``arm_mode=None``; it and the documented ``alarm_mem`` field
    set the new ``AreaState.alarm_memory``. Any other value logs one warning
    and stays ``None``; it is never treated as disarmed. Bare substrings such
    as ``"stay"`` or ``"away"`` no longer match.
  - Area troubles (#102, S2): ``area.get_status`` now reads the documented
    ``troubles`` string into the new ``AreaState.trouble_status`` (state and V2
    snapshot). The undocumented ``trouble`` bool key is no longer read.
  - Barrier typing (#87): ``PanelState.barriers`` is now an explicit
    ``BarrierStateMap`` (``dict[int, BarrierState]``), with public API
    regression tests for complete-inventory rejection, kernel barrier map
    storage, and ``client.barriers`` exposing kernel ``BarrierState``
    instances. Behavior unchanged.
  - Keepalive rescue (#88): a keepalive probe is rescued only by traffic
    received after that probe's own send time. A forced probe queued behind an
    in-flight command no longer uses the command's earlier send time, which
    fixes ``test_o14_keepalive_traffic_rescue`` on Python 3.11.
  - Keepalive observability (#81): new public read-only
    ``E27Kernel.keepalive_stats`` returns a copy of the new ``KeepaliveStats``
    dataclass (``probes_sent``, ``replies``, ``rescued``, ``misses``,
    ``consecutive_missed``, ``last_round_trip_s``, ``max_round_trip_s``),
    counted since the kernel was created. New DEBUG lines: ``E27 keepalive
    armed`` (interval, timeout, max_missed), ``E27 keepalive probe sent``,
    ``E27 keepalive round-trip ok`` (with ``replies``, ``max=`` and
    ``timeout``), ``E27 keepalive missed`` and a rescued-by-later-traffic
    line; counts and timings only, no identifiers. Keepalive timing and the
    miss budget (``keepalive_max_missed = 1``) are unchanged.

  - Keepalive test seam (#79): ``E27Kernel`` accepts optional
    ``KeepaliveTestHooks`` (injectable sleep and keepalive reply-timeout
    scheduling) so offline connection statechart cases O10-O15 run
    deterministically without wall-clock waits. Production keepalive timing is
    unchanged when hooks are unset.
  - ``E27Kernel.connect()`` (#50): set ``panel.connected`` before
    ``start_auto_receive()`` so a disconnect reported by the receive thread
    during connect setup runs the normal link-loss path (abort in-flight work
    and emit ``connected=False``) instead of the pre-connect early return; if
    the session drops in that window, ``connect()`` raises (wrapped like other
    transport connect failures so ``async_connect`` surfaces
    ``Elke27ConnectionError``) and does not emit ``connected=True`` on a dead
    session.
  - Connection events (#80): when HELLO fails for a reason other than a panel
    refusal, the kernel no longer emits an unflagged `ConnectionStateChanged`
    with `connected=False` if the session never reached `connected=True` (same
    pair invariant as a TCP connect failure). Panel HELLO refusals still emit
    `connected=False` with `hello_refused=True`.
  - When a command that carried a user code is refused with panel error 11004,
    11008, or 11037, the library now raises the new public
    ``Elke27CodeRejectedError`` (a subclass of ``Elke27PanelError`` with the
    same ``panel_error_code`` and ``reason``). Panel 11037 is always mapped to
    that type; 11004 and 11008 only when the request included a user code
    (session auth failures without a code stay ``Elke27PanelError``). Other
    panel error codes are unchanged (#76).

  Security Hardening, Barriers, Link Slots, Raw Pass-through (0.3.15)

  - Dev/CI only (no library change): repeat review findings are now checks.
    Ruff enables `SLF001` (private member access; legacy test files are listed
    in per-file-ignores and the list may only shrink) and `BLE001` (blind
    except; the 14 existing library sites carry a line-level `noqa`). pytest
    runs with `xfail_strict = true`. New `test/test_review_guards.py` fails on
    private library access via helpers/imports in new tests, helpers imported
    from another test module, xfails without `raises=` or a linked issue,
    retry/resend wording in a public docstring without a registered behaviour
    test, and new literal-name `getattr`/`hasattr` calls in the library.
  - Dev/CI only: review guards hardened. Ruff `PGH004` (no bare noqa) is on.
    A tokenized noqa ceiling stops new SLF001/BLE001 escapes (any case, comma or
    space separated, bare, and file-level). The cross-test-module import check
    covers every import form, including relative ones. The ruff per-file-ignores
    table is frozen, each legacy test file has a shrink-only private-access
    ceiling (new test files must have none), and only the existing helper
    module may touch private members. Flake8-style file-level noqa headers
    count too. The stale pylint comment in discovery is gone.
  - Linking (security): a link reply with a non-zero ACK byte is now
    logged at WARNING with the ACK byte and payload length only. The decrypted
    reply (which carries the link key and HMAC) is never decoded into or printed
    in any log line.
  - Security round 1 (D2-D8, #71):
    - Secrets out of repr: `LinkKeys`, `E27LinkKeys`, `SessionKeys`,
      `SessionInfo`, `provisioning.Credentials` and the client's internal link
      credentials no longer show key, credential or PIN fields in
      `repr()`/`str()`. `LinkKeys.to_json()` is unchanged (its docstring now
      says it contains secrets).
    - Inbound DEBUG log: the kernel's "Inbound message" line is redacted with
      `redact_for_diagnostics` and is only built when DEBUG is enabled. The
      kernel's redaction now uses the single key set in `redact.py`
      (`redact.SECRET_KEYS`).
    - User PINs are no longer stored. `UserState.pin` is kept for API
      compatibility but is always `None` (deprecated; removal planned for the
      next minor). New `UserState.has_pin: bool` says whether the panel
      reported a PIN.
    - Behaviour change, authenticate PIN cache: the client caches the PIN only
      after the panel accepts `control.authenticate`, and forgets it on
      disconnect, close, an auth failure, a link drop or a session change.
      Re-sending it after a reconnect is now opt-in via the new
      `ClientConfig.reauth_on_reconnect` (default `False`); with it on, the PIN
      is re-sent once per accepted authenticate, on every reconnect whatever the
      outage length. `async_disconnect`, `close` or a link drop cancel a re-auth
      still in flight, and its outcome never restores the PIN. If that re-sent
      authenticate is
      refused, returns an error, or gets no reply within the normal request
      timeout (no reply counts as a refusal), the client logs one WARNING with
      the error code only (never the PIN), marks itself not authenticated (new
      `Elke27Client.authenticated` property is `False`; the authenticated role
      is cleared) and never re-sends the PIN. A link drop that cancels a re-auth
      in flight logs one WARNING (no PIN); later reconnects send no authenticate
      until the caller authenticates again. An unexpected exception in the
      re-auth is a bug, not a refusal: it is logged at ERROR with its traceback
      and the client is marked not authenticated. The CSM refresh after a
      reconnect no longer carries the PIN.
    - Discovery: a unicast `async_discover_host` reply is accepted only from
      the queried address, and the result's `host` is always that address
      (never the address the reply reports). Replies whose listen port is not
      1..65535 (or whose encrypted listen port is not 0..65535) are ignored and
      logged at DEBUG without the payload. Broadcast results are kept;
      `E27System` gains `source_host` and `address_mismatch`.
    - Inbound envelope sequence: the session now tracks the real
      inbound frame sequence number (it was never recorded). A non-increasing value logs one
      WARNING per session (later repeats count at DEBUG); frames are not
      dropped. Tracking resets on each new HELLO session.
    - Limits: the linking discovery buffer is capped at 8 KiB (the newest
      8 KiB are kept) and a JSON object
      split across reads waits for more data instead of failing (a complete
      object that is not valid JSON raises `E27ProtocolError`); a paged
      reply's `block_count` above 256 (`client.MAX_PAGED_BLOCK_COUNT`) is a
      `ProtocolError`; the kernel event deque now defaults to `maxlen=4096`
      (`kernel.DEFAULT_EVENT_QUEUE_MAXLEN`, drop oldest, first drop logged once at
      DEBUG, count in `events_dropped`; subscribers still receive every event). An explicit `event_queue_maxlen` still wins and `0`
      still means unbounded; `ClientConfig.event_queue_maxlen` now defaults to
      `None` (library default).
    - Dependencies: `cryptography>=50.0.0` (46.0.7 to 49.x have OSV
      advisories; 50.0.0 is at or below Home Assistant core's pin, 50.0.2);
      lock updated (cryptography 50.0.2, pytest 9.1.1, pygments 2.21.0). CI
      gains a pip-audit job over the locked dependencies; ignored advisories:
      none.
  - `features.control.build_control_authenticate_payload` now applies the
    client's PIN rules (#67, #68): an all-zero PIN (`0`, `"0000"`), a `bool`, and
    strings with non-ASCII digits (e.g. full-width `"１２３４"`) raise
    `ValueError`. Valid PINs 1..999999 build the same payload as before.
  - Raw pass-through: `async_raw_request` now accepts any JSON value as the
    verb's value, not only a mapping (for example a plain number or boolean),
    and sends it unchanged. Only dict, list,
    str, int, float (finite), bool and None are accepted, by exact type; bytes,
    sets, tuples, NaN/Infinity and other objects raise `Elke27InvalidArgument`
    before sending. Permission still keys only on the exact (domain, verb) pair,
    and the value is never logged.
  - Events (#62, #64): an `output.set_status` or `tstat.set_status` ack that carries
    no new state (usually just the id and `error_code`) no longer emits
    `OutputStatusUpdated` / `TstatStatusUpdated` with the stale cached value.
    The panel's status broadcast (or a re-read) emits the update. An ack that
    does change state still emits. Matches the light ack handling.
  - HELLO (#61, #65): a HELLO reply with no error code but no session (session_id,
    sk or shm absent, null or empty), as seen when two clients contend for the
    same link, now raises the new `E27HelloNoSession` (a `E27ProtocolError`)
    with "Panel refused the session ... (another client may be using this
    link)" instead of "Malformed hello response JSON". It is logged once at
    WARNING with the reply's keys only, and `async_connect` surfaces it as
    `Elke27ProtocolError` with the same text. A field with the wrong type is
    still reported as malformed. The malformed-reply DEBUG line now logs keys
    only, never the encrypted session key values. `ConnectionStateChanged`
    gains `hello_refused` (default `False`), set when session setup failed
    because the panel refused HELLO, so the client does not also log
    "Panel connection lost" for a session that never existed.
  - Barriers (#48): new `async_set_barrier(barrier_id, *, open)` sends one
    `barrier.set_status` (lowercase `open`/`close`) and never retries it (the
    kernel disables transport retries for the route and panel-busy replies are not resent); a
    missing reply raises `Elke27CommandOutcomeUnknownError`. New optional
    `async_refresh_barrier(barrier_id)` does one status read and returns the
    state. `V2BarrierState` gains `is_open` (OPEN -> True, CLOSE/CLOSED -> False,
    anything else -> None), `tamper`, `low_batt` and `rssi`; raw `status` is kept.
  - Linking (#49): linking fails when the panel has no free link slots; the
    link reply then carries an error message and no link keys.
    `async_link` now raises the new public `Elke27LinkSlotsFullError`
    (code `link_slots_full`, not transient) with the panel's raw text in
    `panel_error_message` and its `error_code`, if any, in `panel_error_code`,
    instead of a generic protocol error. Any other panel message in a keyless
    link reply is now included in the protocol error text.
    `Elke27LinkSlotsFullError` subclasses `Elke27Error`, not
    `Elke27ProtocolError`; callers that caught `Elke27ProtocolError` from
    `async_link` for a full link table must also catch the new error.
  - New opt-in raw pass-through that lets an application implement API
    messages the library doesn't natively support, over the library's
    connection. It is off by default, and message and reply contents are
    never logged (#60, #63).
  - Logging: link and authentication frames are no longer hex-dumped in
    debug logs (#60).
  - Framing: the `deframe discard: waiting for startchar` message for bytes
    that arrive before the first frame on a new link is now logged at DEBUG
    instead of ERROR; a discard after the first good frame is logged at
    WARNING (#52, #54).
  - Area status: the `area.get_status no changes` message after a re-read that
    finds nothing new (for example after a disarm) is now logged at DEBUG
    instead of WARNING (#53, #55).
  - Area bypass: the bypass-count message during normal bypass and unbypass
    is now logged at DEBUG instead of WARNING (#57, #58).

  Public Command Result, Typed Package (0.3.14)

  - New public `CommandResult` (frozen dataclass, exported from `elke27_lib`)
    for arm, disarm and zone bypass, so callers no longer need private client
    internals to learn whether the panel status refreshed after a write. Opt in
    with `return_result=True` on `async_arm_area`, `async_disarm_area` and
    `async_set_zone_bypass`; the default still returns `None` (no break).
    Fields: `route` (`"area_set_arm_state"` / `"zone_set_status"`) and
    `status_refresh_ok` (`True` refreshed or confirmed in the reply, `False`
    panel accepted but the follow-up read failed and the entity is marked stale,
    `None` no refresh applied); property `refreshed` is `status_refresh_ok is
    True`. Failures still raise the existing public `Elke27*` exceptions.

  - Ship `py.typed` (PEP 561) in the wheel so type checkers such as mypy
    --strict use the package's inline types.

  Panel MAC Discovery, HELLO Link Errors, Session Close (0.3.13)

  - New public helper `async_discover_host(host, timeout=3.0)` (E1a, panel MAC
    from discovery): sends the discovery request directly to the host's
    discovery port on its own socket, never touching a client session, and
    returns a `DiscoveredPanel` (MAC, IPv4 address, ports, name and serial from
    the discovery reply) or `None` when no valid reply arrives within the
    timeout or the host cannot be resolved.
    `panel_mac` is normalized to 12 uppercase hex characters with no separators.
    Also exported: `normalize_panel_mac(value)`.

  - HELLO errors (refs Tester hardware report 2026-10-13): a HELLO reply that
    carries `error_code` is checked before `session_id` is parsed. 11006
    (`invalid_id`: the client is not linked, or its link was revoked) and 11008
    (the session is not authorized) now raise `Elke27LinkRequiredError` (new optional attributes
    `panel_error_code` / `panel_error_message`) so callers start reauth instead of
    retrying. Other codes raise `Elke27ProtocolError` naming the code. Before, the
    reply surfaced as `Malformed hello response JSON: hello.session_id must be an
    int…` with an ERROR traceback; it is now one WARNING line. The `Result`
    `connect()` path returns `E27HelloLinkRequired` with the codes, not
    `AuthorizationRequired`.

  - Session: a receiver stopped by a deliberate close no longer reports a link
    loss when its blocked `recv` fails after the socket closes (refs #8). Before,
    it could log `Session disconnect: err=SessionIOError` with stale `rx_age`/`tx_age`
    and call `on_disconnected`, which could tear down a session that had already
    reconnected.

  Command Reliability, Fresh Status After Arm/Bypass, Panel Identity (0.3.12)

  - Panel identity (E1 follow-up, refs #40): a placeholder serial from
    the panel's version info request (empty, all zeros, the fixed placeholder the
    panel reports on hardware, all F) is ignored and `PanelInfo.serial` stays `None`, so it is never used as an
    identity. `model` and `firmware` come from the panel's version info; `mac`
    stays `None` (the MAC is only in the discovery reply).
    The version-info reply is now classified RESPONSE, not UNSOLICITED.

  - Panel identity (E1): after HELLO, `async_connect` sends the panel's version info request
    (fire-and-forget: no reply wait, retry or queue slot). The reply fills `PanelSnapshot.panel` `serial`, `mac` (new on
    `PanelMetaState`), `model` and `firmware`. A send failure, an error reply or
    missing fields never break connect: fields not yet known stay `None`, a
    reconnect to the same host:port keeps the last-known values, and a send failure
    is logged at DEBUG. Connecting to a different host:port clears the cached
    identity first. Payload keys were checked on hardware; see the follow-up
    entry above for the field mapping.

  - New public `Elke27CommandOutcomeUnknownError` (subclass of
    `Elke27TimeoutError`, carries `route=(domain, command)`). `async_execute` and the
    command helpers return/raise it when a write was confirmed sent (`on_sent`) but no
    reply arrived before the command deadline; the panel may have applied it, so
    re-read the entity. If the caller cancels after the confirmed send,
    `asyncio.CancelledError` still propagates, with this error as `__cause__`.
    Timeouts before the frame was sent, and read timeouts (the explicit
    `elke27_lib.command_kinds.READ_ONLY_ROUTES` list), stay plain
    `Elke27TimeoutError`. Existing `except Elke27TimeoutError` handlers keep working.

  - After a successful `area_set_arm_state` or `zone_set_status`, the client issues
    a follow-up `area_get_status` / `zone_get_status` (unless the command reply
    already included confirmed arm or bypass fields) so `get_snapshot()` reflects
    panel state when the command returns. The write still succeeds if that read
    fails; `Result.status_refresh_ok` is `False` and the affected area or zone id
    is tracked in `PanelSnapshot.stale_area_ids` / `stale_zone_ids` (with
    `PanelSnapshot.stale` true when any id is stale). Arm/bypass helpers wait
    for the touched entity's status event (not any snapshot version bump), within
    the command timeout (#15).

  - Command transport failures are retried with bounded exponential backoff using
    the existing `request_max_retries` / `request_max_backoff_s` kernel settings
    (#12). Retries apply to reply timeouts and send failures while the session
    stays up, and to panel busy (`ELKERR_ZWAVE_BUSY`, 11039) on `async_execute`.
    Session loss fails queued and in-flight commands immediately for every command
    (reads included), surfaces as `Elke27DisconnectedError` on v2 exception paths,
    and is never automatically resent after reconnect. Each command gets an
    absolute deadline; `async_execute`
    waits for the full transport budget (~16.5 s with defaults: `(retries+1) ×
    5 s timeout + 0.5 s + 1 s backoff`) and cancels kernel retries if the
    caller times out. Transport retries reuse the same JSON `seq` on resend.
    Panel refusals (any other non-zero `error_code`, permission, auth, or invalid
    argument) are never retried. After a confirmed send (`on_sent`), only
    `get_*` read routes and `area.set_arm_state` with `arm_state=DISARMED` may
    retry on reply timeout; every other command (locks, lights, thermostats,
    barriers, other arm states, all `set_*` writes, system mutations, etc.) is
    at-most-once and fails without resend: writes with
    `Elke27CommandOutcomeUnknownError` (#35), reads in `READ_ONLY_ROUTES` that are
    not `get_*` with plain `Elke27TimeoutError`. Pre-send transport
    failures keep the normal retry policy. Disarm is
    always `OutboundPriority.HIGH`, is requeued immediately on transport retry
    (no backoff), and is not delayed behind other commands waiting to retry.
    `kernel.close()` fails every pending command (including send-confirmation
    waiters and transport backoff waiters) before clearing retry timers.

  - Area exit delay: `area.get_status` and periodic status broadcasts expose
    `arm_cmd_state`, `ee_timer`, and `alarm_zone` during the arm exit countdown.
    Public `arming` is `True` only when all four fields are present on the
    snapshot, `alarm_zone == ""` exactly (missing/`None` is not empty),
    `ee_timer` > 0, and the area is disarmed with a pending away/stay command.
    Partial payloads clear any of the four exit-delay fields not included, except
    an `ee_timer`-only tick after a complete four-field payload: accept when
    `0 < new <= previous` (duplicates allowed), ignore when `new > previous`,
    and clear when `new == 0`. A restarted exit timer requires a fresh full
    four-field payload. Reconnect and client snapshot reset clear pending
    exit-delay fields. A stay→away command change without a fresh full
    `get_status` leaves `arming` false; consumers should treat exit-delay skip
    logic only after a full four-field status read.

  - HELLO: restore the socket read timeout after the short pre-HELLO probe;
    `Session.connect()` reapplies `io_timeout_s` when HELLO finishes so the
    receive pump keeps the configured cadence (#33). Pre-HELLO greeting bytes
    log at DEBUG instead of WARNING.

  - Session transport: serialize outbound `send()` with a send-only lock (recv
    stays unlocked on its worker thread), enforce write deadlines with a
    monotonic `io_write_timeout_s` without changing socket `settimeout` (so
    read cadence stays at `io_timeout_s`), log partial sends, tear down the
    session on kernel outbound `SessionIOError` (including no-reply sends), and
    emit a single disconnect when both teardown and the recv thread observe a
    dead socket (#8).
  - Behavior change: commands sent while not connected (no session / encryption
    key) now raise `Elke27DisconnectedError` (transient) from v2 command helpers
    instead of `Elke27PermissionError`. `ConnectionLost` during a command now
    raises `Elke27DisconnectedError` instead of `Elke27TimeoutError`. Callers
    that catch those errors for these cases must update (#13).
  - `async_connect` no longer retries panel auth or link refusals (wrong
    credentials, invalid link keys, and related non-transient errors); those fail
    on the first attempt (#14). Transport-class failures may still be retried
    once. `asyncio.CancelledError` propagates instead of being swallowed during
    connect. A transport failure that will be retried logs `Connect failed
    (attempt 1/2)` at DEBUG only; the final attempt keeps the policy below.
  - Reconnect `async_connect` attempts while the panel is unreachable no longer
    log `Connect failed (attempt n/2)` at ERROR every few seconds (#21). After
    `Panel connection lost`, further transient failures log at DEBUG; the first
    transient failure when the panel was never up logs once at WARNING, then
    DEBUG. Non-transient failures (e.g. invalid link keys) and unrecognized
    connect errors remain ERROR with traceback. The first successful connect
    after warned transient failures logs INFO (`Panel connection established
    after connect failures`); link restore still uses `Panel connection restored`.
    See ADR-0013 keepalive / connection logging notes.
  - Connect error mapping: `E27Timeout` during connect now raises
    `Elke27TimeoutError` (previously `Elke27ProtocolError`). `E27NotReady`
    during connect now raises `Elke27ConnectionError`. Failures wrapped by the
    kernel during connect now map to `Elke27ConnectionError`,
    `Elke27TimeoutError`, `Elke27AuthError`, or `Elke27CryptoError` when the
    underlying cause matches (previously `Elke27ProtocolError`).
  - A HELLO deadline timeout is now retried as transient (`E27HelloTimeout`); a
    malformed HELLO is still permanent.

  Fast Dead-Link Detection, Quieter Connection Logs, async_execute Panel Errors (0.3.11)

  - A dead panel link is detected within seconds instead of ~2 minutes (#18,
    #20). Keepalive probes are scheduled from the last inbound traffic (sends
    no longer postpone them), the first unanswered probe disconnects
    (`keepalive_max_missed` default 2 -> 1), and `keepalive_timeout_s` default
    is 5 s (was 10 s).
  - A request that times out with no inbound traffic since it was sent
    triggers an immediate probe. New `Elke27Client.request_link_check()` lets
    callers do the same (no-op when not connected).
  - Connection loss logs `Panel connection lost` once at WARNING (not the only
    message: `E27 reply timeout`, an in-flight request abort or an interrupted
    keepalive check may also log a WARNING, and each failed reconnect attempt logs
    `Connect failed (attempt n/2)` at ERROR, #21; list not exhaustive); restore
    logs at INFO; a deliberate close/unload logs at DEBUG. `Session disconnect`
    and `keepalive response missing` are INFO (#19, #20).

  - `async_execute` now returns `Elke27PanelError` (with `panel_error_code`,
    `reason`, and a warning log) when the panel answers with a non-zero
    `error_code`, including single and paged responses. Helpers that already
    mapped panel errors; public typed command helpers are unchanged.
  - String PIN validation for `async_execute` and wire coercion now requires
    ASCII digits only (`0`–`9`). Unicode numerals and other non-digit strings
    raise `Elke27InvalidArgument` before anything is sent instead of escaping
    as `ValueError`.
  - Behavior change: the `async_execute` special case that turned panel error
    11008 into the internal `AuthorizationRequired` is removed. A 11008 reply now
    comes back as `Elke27PanelError` with `panel_error_code == 11008` and reason
    "not authorized", like every other panel code.
  - Behavior change: callers of `async_execute` (including
    `control_authenticate`) now get `Elke27InvalidArgument` instead of the
    internal `InvalidPinError` for a bad PIN (non-ASCII-digit string, zero,
    negative, `bool`, or non-integer type). Nothing is sent to the panel (#11).

  Panel Error Reasons, Area Ready, Arm Night, Lights, Zone Bypass (0.3.10)

  - Commands rejected by the panel with a non-zero `error_code` now raise the new
    `Elke27PanelError` (a subclass of `Elke27ProtocolError`) with
    `panel_error_code` and a short `reason` (e.g. "invalid user code", "area not
    ready (open or faulted zones)", "area is in alarm; disarm to clear it first")
    instead of the generic "Operation failed.", and log a warning (#5).
  - `AreaState.ready` is derived from the panel's `ready_status` (`RDY_NOT` ->
    False, other `RDY_*` -> True) when no `ready` boolean is reported, and
    `AreaState.ready_status` is exposed (#6).
  - `async_arm_area(mode=ArmMode.ARMED_NIGHT)` raises `Elke27InvalidArgument`
    before sending: the E27 has Away and Stay arming only (#4).
  - A wrong user code on arm/disarm is answered with 11004; its reason now reads
    "invalid parameter (check the user code)" (#5).
  - `async_set_zone_bypass` sends the PIN as a JSON integer, like arm/disarm (a
    string PIN was answered with 11008), and a panel 11008 reply raises
    `Elke27PanelError` with reason "not authorized" instead of "Operation
    failed." (#10).
  - Light `set_status` acks (`{light_id, error_code}` with no state) no longer
    emit a stale `LightStatusUpdated`; `on` is derived from `level > 0` whenever
    a status reply reports a level (`get_status` sends only `level`), so the
    follow-up `get_status` updates the light (#7). Light status payloads are
    logged at debug level.

  Arm/Disarm PIN Handling (0.3.9)

  - Fixed `async_arm_area` / `async_disarm_area` failing with
    `Elke27ProtocolError: Operation failed` for every string PIN. The generator
    module uses postponed annotations, so the `pin: int` check in
    `_coerce_pin_for_generator` never matched and the generator compared a `str`
    to `0`. Annotations are now resolved with `typing.get_type_hints` (falling
    back to parsing `"int"` / `"int | str"` text).
  - `area.set_arm_state` carries `pin` as a JSON integer, so leading zeros are
    accepted and dropped on the wire (`"0123"` is sent as `123`). All-zero PINs,
    non-digit strings, `bool`, and non-positive ints raise `Elke27InvalidArgument`
    before anything is sent.
  - `async_arm_area` / `async_disarm_area` accept `str | int` PINs; int PINs keep
    their previous behavior.

  Thermostat Setpoint Units (0.3.8)

  - `tstat.set_status` setpoints are sent as whole degrees, as documented in the
    E27 Dealer API, instead of tenths (0.3.5-0.3.7 sent 68 F as 680, which the
    panel stored and the Elk app displayed). Fractional input rounds half up;
    values outside -40..150 raise `ValueError` to reject pre-scaled tenths.
  - Public thermostat temperature, setpoints, and humidity are scaled by the
    precision bits of the status `prec` array (no change for precision 0).

  Panel Snapshot Metadata

  - Added `PanelInfo.panel_name` so public runtime snapshots expose the panel
    display name when the kernel has panel-name metadata.
  - `system.get_attribs` now updates the panel display name in kernel state and
    refreshes the public client snapshot when the panel name changes.

  Zone Area Metadata

  - Added `ZoneState.area_id` to public panel snapshots. The library already tracked
    zone area assignments internally from `zone.get_attribs`; snapshots now expose
    that metadata so consumers can scope zone behavior, such as bypass operations,
    to the correct area.

  Runtime Domain Expansion + Arm/Disarm Flags

  - Added runtime domain support for:
    - lights
    - barriers (garage doors)
    - locks
    - outputs (extended coverage)
    - thermostats (extended coverage)
  - Added full per-domain runtime API shape across the new domains:
    - get_table_info
    - get_configured (paged where applicable)
    - get_attribs
    - get_status
    - set_status (controllable domains)
  - Canonical snapshot and event coverage now include:
    - barriers
    - locks
    - lights
    - outputs
    - thermostats
  - Added/updated live tests for:
    - Plug Dimmer light control
    - Closet Door lock control
    - File Room thermostat status/control
    - new-domain runtime coverage
  - Updated lock command semantics to match Dealer API:
    - set_status status=ON to lock
    - set_status status=OFF to unlock
  - Extended area arm/disarm payload support and public helper signatures with:
    - auto_stay_cancel (default false)
    - exit_delay_cancel (default false)

  Public Client Surface (stable import path)

  - Public import path is elke27_lib.client and HA should use from elke27_lib.client import Elke27Client, Result only. I kept this as the single public entry point
    and avoided HA importing internals.
  - Client construction is lightweight and non‑blocking; feature module imports are deferred to connect() and run off‑loop in async contexts. Docs updated to make
    this explicit.

  Connect/Identity/Stateless Behavior

  - Elke27Client.connect() now requires explicit context every time (panel or session_config, plus protocol identity), and does not rely on any prior link() state or
    stored panel info. The Elk layer no longer stores panel/identity between connects.
  - Protocol identity is consistently named client_identity (no “identity” alias); error messages say “client_identity”.
  - The library explicitly does not store persistence or link keys on disk; HA owns panel info and persistence.

  Readiness Semantics

  - is_ready is now strictly defined and documented as: Session ACTIVE + panel_info present + table_info structure present. It’s monotonic until disconnect.
  - table_info may be placeholders; HA must tolerate missing counts.
  - Added bootstrap_complete_counts (Option A) to indicate when real table_info counts for all domains are available. This flips False→True when real counts arrive.
    (Optional “counts ready” event emitted.)

  Events / Subscription

  - Subscription callbacks receive semantic events only (no raw frames/bytes).
  - subscribe() / unsubscribe() are safe during dispatch; callbacks should not block.
  - Authorization required is surfaced as semantic event (and/or typed exception on command, depending on the command); no PIN prompting in library.

  Typed Error Taxonomy

  - Stable typed errors exposed: AuthorizationRequired, InvalidCredentials (or InvalidLinkKeys), ConnectionLost, ProtocolError/CryptoError. HA sees these via raised
    exceptions and/or semantic events.
  - Missing connect context now maps to a specific missing‑context error code, not AUTH_REQUIRED.

  Snapshots / Inventory Filtering

  - Snapshots are views (not deep copies) for panel_info, table_info, areas, zones, outputs, lights, thermostats.
  - Areas/zones snapshots are filtered to configured IDs only. No capacity slots are exposed to HA.
  - Configured inventory is fetched via area.get_configured / zone.get_configured with paging (block_id/block_count), reassembled in dispatcher with ADR‑0013 rules.
  - Authorization‑required on get_configured surfaces an AuthorizationRequired event; inventory remains partial and HA must tolerate missing configured sets.

  Name Loading

  - Names are loaded via per‑ID area.get_attribs / zone.get_attribs after configured inventory completes.
  - Added AreaState.name / ZoneState.name (Optional[str]) with normalization.
  - Rate‑limited/queued attrib requests to avoid floods; invalid_id is treated as terminal (no retries).

  Discovery Output

  - discovery returns panel identity only: panel_mac, panel_name, panel_serial, panel_host/port; no protocol client identity and no ambiguous “identity” key.

  Sequencing & Paging Reliability (HA‑visible stability)

  - JSON seq now wraps per ADR‑0013, never zero for requests.
  - Encrypted envelope sequence is per‑session and monotonic.
  - Paging reassembly is correlation‑keyed, out‑of‑order safe, and only dispatches fully assembled payloads.
  - Transfers time out and abort cleanly on disconnect; keepalive responses are internal.

  Recent Fixes Directly Impacting HA

  - Paged configured responses now treat string block_id/block_count as paged data, preventing fallback to bitmask and eliminating phantom zones 51‑64 on panels that
    send numeric strings.
  - Added guard for ids above known table sizes and invalid_id streak handling to stop probing.
  - Added inflight window and retry policy: invalid_id is terminal; timeouts retry with backoff.
  - Root‑empty responses now include payload in diagnostic events.
