"""
E27 error contract for provisioning and runtime.

This module defines structured exceptions used by the E27 implementation.
Home Assistant (and other callers) should use these types to decide whether
to retry, re-auth, or initiate provisioning.

Aligned decisions:
- DDR-0019: Provisioning vs Runtime Responsibilities and Module Boundaries
- DDR-0020: api_link Provisioning Failure is Silent; Timeout is the Only Signal
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from .const import E27ErrorCode as PanelErrorCode

if TYPE_CHECKING:
    from typing_extensions import override
else:

    def override(func):  # type: ignore[no-redef]
        return func


class E27ErrorCode(StrEnum):
    """Stable error codes for logging and external mapping."""

    PROVISIONING_REQUIRED = "provisioning_required"
    PROVISIONING_TIMEOUT = "provisioning_timeout"
    LINK_INVALID = "link_invalid"
    AUTH_FAILED = "auth_failed"
    AUTH_REQUIRED = "auth_required"
    INVALID_PIN = "invalid_pin"
    INVALID_CREDENTIALS = "invalid_credentials"
    MISSING_CONTEXT = "missing_context"
    PROTOCOL_ERROR = "protocol_error"
    TRANSPORT_ERROR = "transport_error"
    TIMEOUT = "timeout"
    NOT_READY = "not_ready"
    NOT_AUTHENTICATED = "not_authenticated"
    PERMISSION_DENIED = "permission_denied"
    PANEL_NOT_DISARMED = "panel_not_disarmed"
    INTERNAL_ERROR = "internal_error"


@dataclass(frozen=True, slots=True)
class E27ErrorContext:
    """
    Optional structured context for debugging/logging.

    Keep this safe for logs: do NOT include access codes, passphrases, PINs,
    raw decrypted payloads, or key material.
    """

    host: str | None = None
    port: int | None = None
    phase: str | None = None  # e.g. "discovery", "api_link", "hello", "authenticate", "call"
    detail: str | None = None  # short non-secret info
    seq: int | None = None
    session_id: int | None = None


class E27Error(RuntimeError):
    """
    Base exception for all E27-specific failures.

    `message` should be clear English suitable for logs.
    `code` is a stable identifier suitable for programmatic mapping.
    `context` should never contain secrets.
    """

    def __init__(
        self,
        message: str,
        *,
        code: E27ErrorCode = E27ErrorCode.INTERNAL_ERROR,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.code: E27ErrorCode = code
        self.context: E27ErrorContext | None = context
        self.__cause__: BaseException | None = cause


class E27ProvisioningRequired(E27Error):
    """
    Raised when runtime operation requires link credentials (linkkey/linkhmac),
    but none are available.

    This is the expected signal for a Home Assistant provisioning / reauth flow.
    """

    def __init__(
        self,
        message: str = "Provisioning is required: missing E27 link credentials (linkkey/linkhmac).",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.PROVISIONING_REQUIRED,
            context=context,
            cause=cause,
        )


class E27LinkTimeout(E27Error):
    """Link attempt exceeded its overall deadline (internal)."""

    def __init__(
        self,
        *,
        phase: str,
        total_timeout_s: float,
        api_link_sent: bool = False,
        message: str | None = None,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        self.phase = str(phase)
        self.total_timeout_s = float(total_timeout_s)
        self.api_link_sent = bool(api_link_sent)
        super().__init__(
            message
            or link_timeout_message(
                self.phase, self.total_timeout_s, api_link_sent=self.api_link_sent
            ),
            code=E27ErrorCode.PROVISIONING_TIMEOUT,
            context=context,
            cause=cause,
        )


def link_timeout_message(phase: str, total_timeout_s: float, *, api_link_sent: bool = False) -> str:
    limit = f"{total_timeout_s:g}"
    if phase == "connect":
        return (
            f"Link did not complete within {limit} s: "
            "could not establish a TCP connection to the panel."
        )
    if phase == "discovery":
        return f"Link did not complete within {limit} s: no discovery hello from the panel."
    if phase == "api_link":
        if api_link_sent:
            return f"Link did not complete within {limit} s: no API_LINK reply from the panel."
        return f"Link did not complete within {limit} s: ran out of time before sending API_LINK."
    return f"Link did not complete within {limit} s."


class E27ProvisioningTimeout(E27Error):
    """
    Raised when api_link provisioning fails due to silent non-response.

    Per DDR-0020, incorrect access code and/or passphrase (and some client_identity
    mismatches) may cause the panel to not respond at all.
    """

    def __init__(
        self,
        message: str = (
            "Provisioning failed: the panel did not respond to api_link within the timeout. "
            "Verify access code/passphrase and connectivity, then retry."
        ),
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.PROVISIONING_TIMEOUT,
            context=context,
            cause=cause,
        )


class E27LinkInvalid(E27Error):
    """
    Raised when stored link credentials appear invalid.

    Typical triggers:
    - hello response sk/shm decrypt fails (MAGIC mismatch / invalid plaintext)
    - consistent decrypt/parse failures using a stored linkkey
    """

    def __init__(
        self,
        message: str = (
            "Stored E27 link credentials appear invalid (unable to establish session keys). "
            "Re-provisioning may be required."
        ),
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.LINK_INVALID,
            context=context,
            cause=cause,
        )


class E27AuthFailed(E27Error):
    """
    Raised when authentication fails (e.g., incorrect PIN or access level denied).

    Prefer raising this only when an explicit authenticated response indicates failure
    (e.g., error_code != 0), not for timeouts.
    """

    def __init__(
        self,
        message: str = "Authentication failed (PIN rejected or insufficient privileges).",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.AUTH_FAILED,
            context=context,
            cause=cause,
        )


class E27ProtocolError(E27Error):
    """
    Raised for protocol-level violations.

    Examples:
    - CRC failures after deframing
    - invalid LENGTH fields
    - MAGIC mismatch after decrypt (schema-0)
    - malformed payloads that violate expected invariants
    """

    def __init__(
        self,
        message: str = "E27 protocol error.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.PROTOCOL_ERROR,
            context=context,
            cause=cause,
        )


class E27LinkSlotsFull(E27ProtocolError):
    """
    api_link refused because the panel's client link table is full.

    Internal; the public client maps it to ``Elke27LinkSlotsFullError``.
    ``panel_error_message`` is the panel's raw text (e.g. "Not enough space").
    """

    def __init__(
        self,
        panel_error_message: str | None,
        panel_error_code: int | None = None,
        *,
        context: E27ErrorContext | None = None,
    ) -> None:
        self.panel_error_message: str | None = panel_error_message
        self.panel_error_code: int | None = panel_error_code
        super().__init__(
            f"api_link refused: panel has no free client slots ({panel_error_message!r})",
            context=context,
        )


class ProtocolError(E27ProtocolError):
    """Stable public alias for protocol-level errors."""


class E27TransportError(E27Error):
    """
    Raised for socket/transport failures.

    Examples:
    - connection refused
    - connection reset
    - broken pipe
    - network unreachable
    """

    def __init__(
        self,
        message: str = "E27 transport error (socket/connectivity failure).",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.TRANSPORT_ERROR,
            context=context,
            cause=cause,
        )


class ConnectionLost(E27TransportError):
    """Raised when an established connection is lost."""


class E27Timeout(E27Error):
    """
    Raised for timeouts that are not specifically provisioning timeouts.

    Use for:
    - waiting for a response to an authenticated encrypted call
    - waiting for hello response during runtime
    """

    def __init__(
        self,
        message: str = "E27 operation timed out waiting for a response.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.TIMEOUT,
            context=context,
            cause=cause,
        )


class E27HelloTimeout(E27Timeout):
    """Raised when the HELLO deadline expires before any hello object arrives."""


class E27NotReady(E27Error):
    """
    Raised when an operation is attempted before the session is ready.

    Example:
    - trying to send encrypted commands before hello/auth has completed
    """

    def __init__(
        self,
        message: str = "E27 session is not ready for this operation.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.NOT_READY,
            context=context,
            cause=cause,
        )


class NotAuthenticatedError(E27Error):
    """
    Raised when an operation requires authentication or an encryption session.
    """

    def __init__(
        self,
        message: str = "Authentication required for this operation.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.NOT_AUTHENTICATED,
            context=context,
            cause=cause,
        )


class E27MissingContext(E27Error):
    """
    Raised when required panel/client_identity/session context is missing.
    """

    def __init__(
        self,
        message: str = "Missing required connection context.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.MISSING_CONTEXT,
            context=context,
            cause=cause,
        )


class MissingContext(E27MissingContext):
    """Stable public alias for missing connection context."""


class AuthorizationRequired(E27Error):
    """
    Raised when an operation requires authorization/provisioning.
    """

    def __init__(
        self,
        message: str = "Authorization is required for this operation.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.AUTH_REQUIRED,
            context=context,
            cause=cause,
        )


class PermissionDeniedError(E27Error):
    """
    Raised when current credentials are insufficient for a command.
    """

    def __init__(
        self,
        message: str = "Permission denied for this operation.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.PERMISSION_DENIED,
            context=context,
            cause=cause,
        )


class PanelNotDisarmedError(E27Error):
    """
    Raised when a command requires all areas to be disarmed.
    """

    def __init__(
        self,
        message: str = "Panel must be fully disarmed for this operation.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.PANEL_NOT_DISARMED,
            context=context,
            cause=cause,
        )


class InvalidCredentials(E27Error):
    """
    Raised when provided credentials are invalid or rejected.
    """

    def __init__(
        self,
        message: str = "Credentials were rejected or are invalid.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.INVALID_CREDENTIALS,
            context=context,
            cause=cause,
        )


class InvalidLinkKeys(E27Error):
    """
    Raised when stored link keys cannot establish a session.
    """

    def __init__(
        self,
        message: str = "Stored link keys are invalid or rejected.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.LINK_INVALID,
            context=context,
            cause=cause,
        )


class InvalidPin(E27Error):
    """
    Raised when authentication fails due to an invalid PIN.
    """

    def __init__(
        self,
        message: str = "PIN was rejected or is invalid.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.INVALID_PIN,
            context=context,
            cause=cause,
        )


class MissingPinError(E27Error):
    """
    Raised when a command requires a PIN but none was provided.
    """

    def __init__(
        self,
        message: str = "PIN required for this command.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.INVALID_PIN,
            context=context,
            cause=cause,
        )


class InvalidPinError(E27Error):
    """
    Raised when a command PIN is invalid.
    """

    def __init__(
        self,
        message: str = "PIN must be a positive integer.",
        *,
        context: E27ErrorContext | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(
            message,
            code=E27ErrorCode.INVALID_PIN,
            context=context,
            cause=cause,
        )


class CryptoError(ProtocolError):
    """Raised for crypto/framing/CRC failures treated as protocol errors."""


def _scrub_text(text: str) -> str:
    if not text:
        return text
    replacements = (
        "passphrase",
        "access_code",
        "accesscode",
        "pin",
        "linkkey",
        "linkhmac",
        "tempkey",
        "session_key",
        "token",
    )
    scrubbed = text
    for key in replacements:
        lowered = scrubbed.lower()
        idx = lowered.find(key)
        if idx == -1:
            continue
        end = len(scrubbed)
        for sep in (" ", ",", ";", ")"):
            pos = scrubbed.find(sep, idx)
            if pos != -1:
                end = min(end, pos)
        scrubbed = scrubbed[: idx + len(key)] + "=***" + scrubbed[end:]
    return scrubbed


class Elke27Error(Exception):
    """
    Base exception for v2 public API errors.

    These errors are exceptions-only and safe to surface to callers.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str,
        is_transient: bool,
        user_message: str | None = None,
    ) -> None:
        safe_message = _scrub_text(user_message or message)
        super().__init__(safe_message)
        self.code: str = code
        self.is_transient: bool = is_transient
        self.user_message: str = safe_message

    @override
    def __str__(self) -> str:
        return self.user_message

    @override
    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}(code={self.code!r}, "
            f"is_transient={self.is_transient!r}, user_message={self.user_message!r})"
        )


class Elke27TransientError(Elke27Error):
    def __init__(
        self, message: str, *, code: str = "transient", user_message: str | None = None
    ) -> None:
        super().__init__(message, code=code, is_transient=True, user_message=user_message)


class Elke27ConnectionError(Elke27TransientError):
    def __init__(
        self, message: str = "Connection error.", *, user_message: str | None = None
    ) -> None:
        super().__init__(message, code="connection_error", user_message=user_message)


class Elke27TimeoutError(Elke27TransientError):
    def __init__(
        self, message: str = "Operation timed out.", *, user_message: str | None = None
    ) -> None:
        super().__init__(message, code="timeout", user_message=user_message)


class Elke27LinkTimeoutError(Elke27TimeoutError):
    """Overall ``async_link`` deadline expired in connect, discovery, or API_LINK."""

    def __init__(
        self,
        message: str,
        *,
        phase: str,
        total_timeout_s: float,
        user_message: str | None = None,
    ) -> None:
        self.phase = str(phase)
        self.total_timeout_s = float(total_timeout_s)
        super().__init__(message, user_message=user_message)


class Elke27CommandOutcomeUnknownError(Elke27TimeoutError):
    """The command frame was confirmed sent, but no reply arrived before the deadline.

    The panel may or may not have applied the command. Callers should re-read the
    affected entity instead of assuming failure. ``route`` is ``(domain, command)``.
    Timeouts before the frame was sent stay plain ``Elke27TimeoutError``.

    Also raised when a command is accepted (``error_code`` 0) but the status
    could not be confirmed in ``get_snapshot()`` (see ``status_refresh_ok`` in
    ``docs/CLIENT_CONTRACT.md``); the write may still have been applied on the
    panel.
    """

    def __init__(
        self,
        route: tuple[str, str],
        message: str | None = None,
        *,
        user_message: str | None = None,
    ) -> None:
        self.route: tuple[str, str] = (str(route[0]), str(route[1]))
        super().__init__(
            message
            or f"No reply to {self.route[0]}.{self.route[1]} after it was sent; outcome unknown.",
            user_message=user_message,
        )


class Elke27DisconnectedError(Elke27TransientError):
    def __init__(self, message: str = "Disconnected.", *, user_message: str | None = None) -> None:
        super().__init__(message, code="disconnected", user_message=user_message)


class Elke27AuthError(Elke27Error):
    def __init__(
        self, message: str = "Authentication failed.", *, user_message: str | None = None
    ) -> None:
        super().__init__(message, code="auth", is_transient=False, user_message=user_message)


class Elke27LinkSlotsFullError(Elke27Error):
    """Linking failed: the panel has no free client (network device) slots.

    The user must remove an old network device/link on the panel, then retry.
    `panel_error_message` keeps the panel's raw text (e.g. "Not enough space");
    `panel_error_code` is the panel's error_code when it sent one.
    """

    def __init__(
        self,
        message: str = "The panel has no free client slots.",
        *,
        user_message: str | None = None,
        panel_error_code: int | None = None,
        panel_error_message: str | None = None,
    ) -> None:
        self.panel_error_code: int | None = panel_error_code
        self.panel_error_message: str | None = panel_error_message
        super().__init__(
            message, code="link_slots_full", is_transient=False, user_message=user_message
        )


class Elke27LinkRequiredError(Elke27Error):
    """Link credentials are missing or were rejected; the caller should re-link (reauth).

    `panel_error_code` / `panel_error_message` carry the panel's HELLO rejection
    (for example 11006 / "invalid_id") when that is the cause, else None.
    """

    def __init__(
        self,
        message: str = "Linking required.",
        *,
        user_message: str | None = None,
        panel_error_code: int | None = None,
        panel_error_message: str | None = None,
    ) -> None:
        self.panel_error_code: int | None = panel_error_code
        self.panel_error_message: str | None = panel_error_message
        super().__init__(
            message, code="link_required", is_transient=False, user_message=user_message
        )


class Elke27PermissionError(Elke27Error):
    def __init__(
        self,
        message: str = "Permission denied.",
        *,
        user_message: str | None = None,
    ) -> None:
        super().__init__(message, code="permission", is_transient=False, user_message=user_message)


class Elke27PinRequiredError(Elke27Error):
    def __init__(
        self,
        message: str = "A PIN is required to perform this action.",
        *,
        user_message: str | None = None,
    ) -> None:
        super().__init__(
            message, code="pin_required", is_transient=False, user_message=user_message
        )


class Elke27ProtocolError(Elke27Error):
    def __init__(
        self, message: str = "Protocol error.", *, user_message: str | None = None
    ) -> None:
        super().__init__(message, code="protocol", is_transient=False, user_message=user_message)


class Elke27SnapshotPublicationError(Elke27ProtocolError):
    """Snapshot update tied to a command reply could not be published."""

    def __init__(
        self,
        message: str = "Snapshot publication failed.",
        *,
        user_message: str | None = None,
    ) -> None:
        super().__init__(message, user_message=user_message)


class Elke27PanelError(Elke27ProtocolError):
    """The panel answered a command with a non-zero ``error_code``.

    ``panel_error_code`` is the raw E27 error code (e.g. 11037) and ``reason`` a
    short English description (e.g. "invalid PIN"). Subclasses
    ``Elke27ProtocolError`` so existing handlers keep working.
    """

    def __init__(
        self,
        panel_error_code: int,
        reason: str,
        *,
        message: str | None = None,
    ) -> None:
        text = message or f"Panel rejected the request: {reason} (error {panel_error_code})."
        super().__init__(text)
        self.code = "panel_error"
        self.panel_error_code: int = panel_error_code
        self.reason: str = reason


CODE_REJECTED_PANEL_ERROR_CODES: frozenset[int] = frozenset(
    {
        int(PanelErrorCode.ELKERR_INVALID_PARAM),
        int(PanelErrorCode.ELKERR_NOAUTH),
        int(PanelErrorCode.ELKERR_INVALID_PIN),
    }
)


class Elke27CodeRejectedError(Elke27PanelError):
    """The panel refused a command because the user code was wrong or not authorized.

    Subclass of ``Elke27PanelError`` when the request carried a user code and the
    panel answered with 11004 or 11008, or for 11037 in any case.
    ``panel_error_code`` and ``reason`` are unchanged; use ``isinstance`` instead of
    comparing error numbers in integrations.
    """


def panel_error_from_code(
    panel_error_code: int,
    reason: str,
    *,
    user_code_sent: bool = False,
) -> Elke27PanelError:
    """Build the public panel error for a non-zero panel ``error_code``."""
    code = int(panel_error_code)
    if code == int(PanelErrorCode.ELKERR_INVALID_PIN):
        return Elke27CodeRejectedError(code, reason)
    if user_code_sent and code in CODE_REJECTED_PANEL_ERROR_CODES:
        return Elke27CodeRejectedError(code, reason)
    return Elke27PanelError(code, reason)


class E27PanelErrorResponse(E27Error):
    """Internal: a command response carried a non-zero panel ``error_code``."""

    def __init__(self, command_key: str, panel_error_code: int) -> None:
        super().__init__(f"{command_key} failed with error_code={panel_error_code}")
        self.command_key: str = command_key
        self.panel_error_code: int = panel_error_code


class Elke27CryptoError(Elke27Error):
    def __init__(
        self, message: str = "Cryptographic error.", *, user_message: str | None = None
    ) -> None:
        super().__init__(message, code="crypto", is_transient=False, user_message=user_message)


class Elke27InvalidArgument(ValueError):
    """Programmer error for invalid arguments in the v2 API."""

    @override
    def __str__(self) -> str:
        return _scrub_text(super().__str__())

    @override
    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({self.__str__()!r})"


class Elke27PanelApplicationFirmwareUnknownError(Elke27InvalidArgument):
    """Arm night was requested before application firmware is known."""


class Elke27NightArmFirmwareTooOldError(Elke27InvalidArgument):
    """Panel application firmware is below the arm night minimum."""

    def __init__(
        self,
        message: str,
        *,
        required: tuple[int, ...],
        actual: tuple[int, ...],
    ) -> None:
        super().__init__(message)
        self.required: tuple[int, ...] = required
        self.actual: tuple[int, ...] = actual


class Elke27StayInstantRequiredError(Elke27Error):
    """Arm night failed because Stay Instant is unavailable for the area."""

    _DEFAULT_MESSAGE = "Stay Instant must be enabled in area settings."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message or self._DEFAULT_MESSAGE,
            code="stay_instant_required",
            is_transient=False,
        )


class E27HelloLinkRequired(E27ProvisioningRequired):
    """The panel rejected HELLO with a link/auth error code (e.g. 11006 invalid_id).

    The client sn is not linked on the panel or the link was revoked; recovery is
    to re-link. Maps to the public `Elke27LinkRequiredError`.
    """

    def __init__(
        self,
        panel_error_code: int,
        panel_error_message: str | None = None,
        *,
        context: E27ErrorContext | None = None,
    ) -> None:
        self.panel_error_code = panel_error_code
        self.panel_error_message = panel_error_message
        super().__init__(
            f"Panel rejected HELLO: error_code={panel_error_code}"
            f" ({panel_error_message or 'no message'}); linking required.",
            context=context,
        )


class E27HelloNoSession(E27ProtocolError):
    """The panel answered HELLO without a session (no session_id/sk/shm) and no
    error code (#61).

    Seen when two clients contend for the same link serial: the panel refuses
    the new session rather than sending a corrupt frame. Not a protocol or
    firmware bug; back off before reconnecting.
    """

    def __init__(self, missing: tuple[str, ...], *, context: E27ErrorContext | None = None):
        self.missing = missing
        super().__init__(
            "Panel refused the session: HELLO reply had no "
            f"{'/'.join(missing)} (another client may be using this link).",
            context=context,
        )


class E27HelloRejected(E27ProtocolError):
    """The panel rejected HELLO with a non-link error code."""

    def __init__(
        self,
        panel_error_code: int,
        panel_error_message: str | None = None,
        *,
        context: E27ErrorContext | None = None,
    ) -> None:
        self.panel_error_code = panel_error_code
        self.panel_error_message = panel_error_message
        super().__init__(
            f"Panel rejected HELLO: error_code={panel_error_code}"
            f" ({panel_error_message or 'no message'}).",
            context=context,
        )
