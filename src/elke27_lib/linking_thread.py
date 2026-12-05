from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import select
import socket
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Protocol, cast

from .errors import (
    E27ErrorContext,
    E27LinkSlotsFull,
    E27ProtocolError,
    E27ProvisioningTimeout,
    E27TransportError,
)
from .framing_loop import DeframeState, deframe_feed
from .link_deadline import LinkDeadline
from .presentation_loop import decrypt_api_link_response

LOG = logging.getLogger(__name__)

# Fixed IV for api_link and hello flows
API_LINK_IV: Final[bytes] = bytes(range(16))  # 00 01 02 ... 0f (Java initVectorBytes)


class SocketLike(Protocol):
    def gettimeout(self) -> float | None: ...
    def settimeout(self, *args: Any, **kwargs: Any) -> object: ...
    def recv(self, *args: Any, **kwargs: Any) -> bytes: ...
    def sendall(self, *args: Any, **kwargs: Any) -> object: ...


def _as_mapping(obj: object) -> Mapping[str, Any] | None:
    if isinstance(obj, Mapping):
        return cast(Mapping[str, Any], obj)
    return None


@dataclass(frozen=True, slots=True)
class E27Identity:
    """Identity values sent during provisioning/hello."""

    mn: str
    sn: str
    fwver: str
    hwver: str
    osver: str


@dataclass(frozen=True, slots=True)
class E27LinkKeys:
    """Results of api_link provisioning."""

    # Secrets: kept out of repr()/str().
    tempkey_hex: str = field(repr=False)  # 16 bytes -> 32 hex chars
    linkkey_hex: str = field(repr=False)  # 16 bytes -> 32 hex chars
    linkhmac_hex: str = field(repr=False)  # observed 20 bytes -> 40 hex chars (panel-specific)


def _sha1_hex_lower(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest().lower()


def _random_cnonce_hex_lower(nbytes: int = 20) -> str:
    # Node-RED prototype used 20 bytes (40 hex chars)
    return os.urandom(nbytes).hex().lower()


def _parse_concatenated_json_objects(s: str) -> list[str]:
    """
    Panel may send multiple JSON objects back-to-back (e.g. discovery hello + LOCAL).
    Returns each top-level JSON object string.
    """
    out: list[str] = []
    depth = 0
    start = 0
    in_string = False
    escape = False

    for i, ch in enumerate(s):
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append(s[start : i + 1])

    if depth != 0:
        raise ValueError("Unbalanced braces in concatenated JSON stream")

    return out


def recv_cleartext_json_objects(
    sock: SocketLike, timeout_s: float = 5.0
) -> list[dict[str, object]]:
    """
    Read some bytes and parse 1..N concatenated JSON objects.

    This is used for:
    - discovery hello (ELKWC2017)
    - hello response (clear JSON)
    """
    sock.settimeout(timeout_s)
    try:
        data = sock.recv(4096)
    except TimeoutError as e:
        raise E27ProvisioningTimeout(
            "Timed out waiting for cleartext JSON from panel.",
            context=E27ErrorContext(phase="cleartext_recv"),
            cause=e,
        ) from e
    except OSError as e:
        raise E27TransportError(
            f"Socket error receiving cleartext JSON: {e}",
            context=E27ErrorContext(phase="cleartext_recv"),
            cause=e,
        ) from e

    if not data:
        raise E27TransportError(
            "Socket closed while waiting for cleartext JSON.",
            context=E27ErrorContext(phase="cleartext_recv"),
        )

    s = data.decode("utf-8", errors="replace").strip()
    objs: list[dict[str, object]] = []
    for part in _parse_concatenated_json_objects(s):
        try:
            objs.append(json.loads(part))
        except json.JSONDecodeError as e:
            raise E27ProtocolError(
                f"Failed to decode cleartext JSON object: {e}",
                context=E27ErrorContext(phase="cleartext_json_decode"),
                cause=e,
            ) from e
    return objs


# Upper bound on buffered discovery bytes while waiting for the nonce.
DISCOVERY_BUFFER_MAX = 8 * 1024


def _abort_if_cancelled(cancel_event: threading.Event | None, *, phase: str) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise E27TransportError(
            "Link cancelled.",
            context=E27ErrorContext(phase=phase),
        )


def _poll_tcp_connect(
    sock: socket.socket,
    address: tuple[str, int],
    deadline: LinkDeadline,
    cancel_event: threading.Event | None,
) -> None:
    if deadline.expired():
        deadline.raise_if_expired("connect")
    _abort_if_cancelled(cancel_event, phase="connect")
    was_blocking = sock.getblocking()
    sock.setblocking(False)
    try:
        err = sock.connect_ex(address)
        if err in (0, errno.EISCONN):
            return
        if err not in (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY):
            raise E27TransportError(
                f"TCP connect failed: {err}",
                context=E27ErrorContext(phase="connect"),
            )
        while True:
            _abort_if_cancelled(cancel_event, phase="connect")
            if deadline.expired():
                deadline.raise_if_expired("connect")
            slice_s = deadline.slice_timeout()
            _readable, writable, exceptlist = select.select([], [sock], [sock], slice_s)
            del _readable
            _abort_if_cancelled(cancel_event, phase="connect")
            if not writable and not exceptlist:
                continue
            pending = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if pending in (0, errno.EISCONN):
                return
            raise E27TransportError(
                f"TCP connect failed: {pending}",
                context=E27ErrorContext(phase="connect"),
            )
    finally:
        sock.setblocking(was_blocking)


def wait_for_discovery_nonce(
    sock: SocketLike,
    *,
    deadline: LinkDeadline,
    cancel_event: threading.Event | None = None,
) -> str:
    """
    Wait for discovery hello containing ELKWC2017 and return nonce string.

    The receive buffer is capped at DISCOVERY_BUFFER_MAX bytes. A JSON object
    split across reads (unbalanced braces) means "need more data".
    """
    buf = bytearray()
    seen_hello = False

    while True:
        _abort_if_cancelled(cancel_event, phase="discovery")
        if deadline.expired():
            deadline.raise_if_expired("discovery")
        sock.settimeout(deadline.slice_timeout())
        try:
            chunk = sock.recv(4096)
        except TimeoutError:
            continue
        except OSError as e:
            raise E27TransportError(
                f"Socket error waiting for discovery: {e}",
                context=E27ErrorContext(phase="discovery_recv"),
                cause=e,
            ) from e

        if not chunk:
            raise E27TransportError(
                "Socket closed while waiting for discovery hello.",
                context=E27ErrorContext(phase="discovery_recv"),
            )

        buf.extend(chunk)
        if len(buf) > DISCOVERY_BUFFER_MAX:
            LOG.debug(
                "Discovery buffer over %d bytes without a nonce; discarding older bytes",
                DISCOVERY_BUFFER_MAX,
            )
            del buf[:-DISCOVERY_BUFFER_MAX]
        if not seen_hello:
            if "ELKWC2017" not in buf.decode("utf-8", errors="ignore"):
                continue
            seen_hello = True

        try:
            nonce, local = parse_discovery_hello_and_local(bytes(buf))
        except json.JSONDecodeError as e:
            raise E27ProtocolError(
                "Discovery hello is not valid JSON.",
                context=E27ErrorContext(phase="discovery_parse"),
                cause=e,
            ) from e
        except ValueError:
            continue
        if local is not None:
            LOG.debug("Discovery LOCAL timestamp: %s", local)
        if nonce is not None:
            return nonce
        buf.clear()


def recv_cleartext_json_objects_from_bytes(data: bytes) -> list[dict[str, object]]:
    s = data.decode("utf-8", errors="replace").strip()
    objs: list[dict[str, object]] = []
    for part in _parse_concatenated_json_objects(s):
        if not part:
            continue
        objs.append(json.loads(part))
    return objs


def parse_discovery_hello_and_local(data: bytes) -> tuple[str | None, str | None]:
    """
    Parse concatenated discovery JSON and extract nonce + LOCAL timestamp if present.
    """
    nonce: str | None = None
    local: str | None = None
    objs = recv_cleartext_json_objects_from_bytes(data)
    for obj in objs:
        if "nonce" in obj:
            nonce = str(obj["nonce"])
        if "LOCAL" in obj:
            local = str(obj["LOCAL"])
    return nonce, local


def derive_pass_and_tempkey(
    *,
    access_code: str,
    passphrase: str,
    nonce: str,
    mn: str,
    sn: str,
) -> tuple[str, str]:
    """
    Matches the Node-RED prototype derivation:

      hash1 = sha1("{access_code}:{sn}:{passphrase}")
      hash2 = sha1("{sn}:{nonce}:{mn}")
      hash3 = sha1("{hash1}:{cnonce}:{hash2}")

    pass = first 8 hex chars of hash3
    tempkey = remaining hex chars of hash3 (32 hex chars -> 16 bytes AES key)
    """
    # IMPORTANT: This matches the Node-RED logic that worked against the panel.
    _hash1 = _sha1_hex_lower(f"{access_code}:{sn}:{passphrase}")
    _hash2 = _sha1_hex_lower(f"{sn}:{nonce}:{mn}")
    # cnonce is included later (hash3), so caller must pass it in
    raise RuntimeError(
        "derive_pass_and_tempkey requires cnonce; use derive_pass_tempkey_with_cnonce."
    )


def derive_pass_tempkey_with_cnonce(
    *,
    access_code: str,
    passphrase: str,
    nonce: str,
    cnonce: str,
    mn: str,
    sn: str,
) -> tuple[str, str]:
    hash1 = _sha1_hex_lower(f"{access_code}:{sn}:{passphrase}")
    hash2 = _sha1_hex_lower(f"{sn}:{nonce}:{mn}")
    hash3 = _sha1_hex_lower(f"{hash1}:{cnonce}:{hash2}")
    return hash3[:8].lower(), hash3[8:].lower()


def build_api_link_request(
    *,
    seq: int,
    client_identity: E27Identity,
    pass_hex8: str,
    cnonce_hex: str,
) -> str:
    msg = {
        "seq": seq,
        "api_link": {
            "pass": pass_hex8,
            "cnonce": cnonce_hex,
            "mn": client_identity.mn,
            "sn": client_identity.sn,
            "fwver": client_identity.fwver,
            "hwver": client_identity.hwver,
            "osver": client_identity.osver,
        },
    }
    return json.dumps(msg, separators=(",", ":"))


def send_unframed_json(sock: SocketLike, json_text: str) -> None:
    """
    api_link request is cleartext and NOT link-framed.
    hello request is cleartext and NOT link-framed.
    """
    try:
        sock.sendall(json_text.encode("utf-8"))
    except OSError as e:
        raise E27TransportError(
            f"Socket error sending cleartext JSON: {e}",
            context=E27ErrorContext(phase="cleartext_send"),
            cause=e,
        ) from e


def perform_api_link(
    *,
    sock: SocketLike,
    client_identity: E27Identity,
    access_code: str,
    passphrase: str,
    mn_for_hash: str,
    discovery_nonce: bytes,
    seq: int = 110,
    deadline: LinkDeadline,
    cancel_event: threading.Event | None = None,
) -> E27LinkKeys:
    """
    Provisioning exchange (connect, discovery, and API_LINK share one ``deadline``):

    - derive pass/tempkey from (access_code, passphrase, nonce, mn, sn, cnonce)
    - send api_link (clear/unframed)
    Returns: E27LinkKeys

    Per DDR-0020, incorrect creds may yield no API_LINK response; expiry raises
    ``E27LinkTimeout`` with ``phase=\"api_link\"``.
    """
    cnonce = _random_cnonce_hex_lower(20)

    nonce_text = discovery_nonce.decode("utf-8", errors="replace")

    pass8, tempkey = derive_pass_tempkey_with_cnonce(
        access_code=access_code,
        passphrase=passphrase,
        nonce=nonce_text,
        cnonce=cnonce,
        mn=mn_for_hash,
        sn=client_identity.sn,
    )

    req = build_api_link_request(
        seq=seq, client_identity=client_identity, pass_hex8=pass8, cnonce_hex=cnonce
    )
    if deadline.expired():
        deadline.raise_if_expired("api_link", api_link_sent=False)
    _abort_if_cancelled(cancel_event, phase="api_link")
    sock.settimeout(deadline.slice_timeout())
    try:
        send_unframed_json(sock, req)
    except E27TransportError as e:
        if deadline.expired() and isinstance(e.__cause__, TimeoutError):
            deadline.raise_if_expired("api_link", api_link_sent=False)
        raise

    state = DeframeState()
    frame_no_crc: bytes | None = None

    while True:
        _abort_if_cancelled(cancel_event, phase="api_link")
        if deadline.expired():
            deadline.raise_if_expired("api_link", api_link_sent=True)
        sock.settimeout(deadline.slice_timeout())
        try:
            chunk = sock.recv(4096)
        except TimeoutError:
            continue
        except OSError as e:
            raise E27TransportError(
                f"Socket error receiving api_link response: {e}",
                context=E27ErrorContext(phase="api_link_recv"),
                cause=e,
            ) from e

        if not chunk:
            raise E27TransportError(
                "Socket closed while waiting for api_link response.",
                context=E27ErrorContext(phase="api_link_recv"),
            )

        for res in deframe_feed(state, chunk):
            if res.ok and res.frame_no_crc:
                frame_no_crc = res.frame_no_crc
                break
        if frame_no_crc is not None:
            break

    if frame_no_crc is None:
        deadline.raise_if_expired("api_link", api_link_sent=True)

    # frame_no_crc = protocol(1) + length_le(2) + data_frame(...)
    if len(frame_no_crc) < 3:
        raise E27ProtocolError(
            "Framed api_link response too short (missing header).",
            context=E27ErrorContext(
                phase="api_link_recv", detail=f"frame_no_crc_len={len(frame_no_crc)}"
            ),
        )

    ciphertext = frame_no_crc[3:]
    if not ciphertext:
        raise E27ProtocolError(
            "Framed api_link response contained empty ciphertext payload.",
            context=E27ErrorContext(phase="api_link_recv"),
        )

    ack, json_bytes = decrypt_api_link_response(
        protocol_byte=frame_no_crc[0],
        ciphertext=ciphertext,
        tempkey_hex=tempkey,
        iv=API_LINK_IV,
    )
    # Lengths only: api_link frames carry link credentials.
    LOG.debug("api_link frame_no_crc len=%d ciphertext len=%d", len(frame_no_crc), len(ciphertext))
    LOG.debug("api_link decrypted ack=0x%02x bytes_len=%d", ack, len(json_bytes))

    # Most captures show 0x00 ACK; log and continue if a different ACK is used.
    if ack != 0x00:
        # ACK byte and length only: the decrypted reply carries the link key and HMAC.
        LOG.warning(
            "api_link nonzero ACK 0x%02x; continuing decode; bytes_len=%d", ack, len(json_bytes)
        )

    # Panel may concatenate JSON objects back-to-back; parse the first one with api_link.
    try:
        text = json_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as e:
        LOG.warning("api_link decrypted bytes not UTF-8; len=%d", len(json_bytes))
        raise E27ProtocolError(
            "api_link decrypt produced non-UTF-8 payload.",
            context=E27ErrorContext(phase="api_link_parse"),
            cause=e,
        ) from e
    objs = _parse_concatenated_json_objects(text)
    if not objs:
        raise E27ProtocolError(
            "api_link decrypt produced no JSON objects.",
            context=E27ErrorContext(phase="api_link_parse"),
        )

    parsed = None
    decoded: list[object] = []
    for s in objs:
        o = json.loads(s)
        decoded.append(o)
        if isinstance(o, dict) and "api_link" in o:
            parsed = cast(dict[str, object], o)
            break

    if parsed is None:
        # A refusal may come back as a bare error object with no api_link.
        for o in decoded:
            if isinstance(o, dict):
                _raise_panel_link_error(cast(dict[str, object], o))
        raise E27ProtocolError(
            "api_link decrypt JSON did not contain an 'api_link' object.",
            context=E27ErrorContext(phase="api_link_parse"),
        )

    linkkey_hex, linkhmac_hex = parse_api_link_response_json(parsed)
    return E27LinkKeys(
        tempkey_hex=tempkey,
        linkkey_hex=linkkey_hex,
        linkhmac_hex=linkhmac_hex,
    )


def parse_api_link_response_json(obj: dict[str, object]) -> tuple[str, str]:
    """
    Parse decrypted JSON (after ack byte stripped) for api_link response.
    Returns (linkkey_hex, linkhmac_hex).
    """
    try:
        api_link = _as_mapping(obj.get("api_link"))
        if api_link is None:
            raise KeyError("api_link")
        linkkey = str(api_link.get("enc", "")).strip()
        linkhmac = str(api_link.get("hmac", "")).strip()
        err = _coerce_intish(api_link.get("error_code", 0), default=0)
    except (KeyError, TypeError, ValueError) as e:
        raise E27ProtocolError(
            f"Malformed api_link response JSON: {e}",
            context=E27ErrorContext(phase="api_link_parse"),
            cause=e,
        ) from e

    if err != 0 or not linkkey or not linkhmac:
        # No usable keys: surface the panel's own error text when it sent one.
        _raise_panel_link_error(api_link)

    if err != 0:
        # Panel *can* return error_code in decrypted json (once you got a response),
        # but wrong access/passphrase may be silent and never reach this point.
        raise E27ProtocolError(
            f"api_link returned error_code={err}",
            context=E27ErrorContext(phase="api_link_parse", detail=f"error_code={err}"),
        )

    return linkkey, linkhmac


def _coerce_intish(value: object, *, default: int | None = None) -> int:
    if value is None and default is not None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise ValueError("api_link.error_code must be an int or digit string")


_LINK_SLOTS_FULL_MESSAGES: Final[tuple[str, ...]] = ("not enough space",)


def do_tcp_api_link(
    host: str,
    port: int,
    *,
    client_identity: E27Identity,
    access_code: str,
    passphrase: str,
    deadline: LinkDeadline,
    cancel_event: threading.Event | None = None,
) -> E27LinkKeys:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if deadline.expired():
            deadline.raise_if_expired("connect")
        _abort_if_cancelled(cancel_event, phase="connect")
        _poll_tcp_connect(sock, (host, port), deadline, cancel_event)
        if deadline.expired():
            deadline.raise_if_expired("discovery")
        _abort_if_cancelled(cancel_event, phase="discovery")
        nonce = wait_for_discovery_nonce(sock, deadline=deadline, cancel_event=cancel_event)
        if deadline.expired():
            deadline.raise_if_expired("api_link", api_link_sent=False)
        _abort_if_cancelled(cancel_event, phase="api_link")
        nonce_bytes = nonce.encode("utf-8")
        return perform_api_link(
            sock=sock,
            client_identity=client_identity,
            access_code=access_code,
            passphrase=passphrase,
            mn_for_hash=client_identity.mn,
            discovery_nonce=nonce_bytes,
            seq=110,
            deadline=deadline,
            cancel_event=cancel_event,
        )
    finally:
        with contextlib.suppress(OSError):
            sock.close()


def _raise_panel_link_error(obj: Mapping[str, object]) -> None:
    """
    Raise for a panel error carried in an api_link reply without link keys.

    "Not enough space" (the panel's client link table is full) raises
    E27LinkSlotsFull; any other panel message raises E27ProtocolError with it.
    Returns when the object carries no error_message/error_text.
    """
    raw_message = obj.get("error_message", obj.get("error_text"))
    message = str(raw_message).strip() if raw_message is not None else None
    try:
        code: int | None = _coerce_intish(obj.get("error_code"), default=0) or None
    except ValueError:
        code = None
    if not message:
        return
    context = E27ErrorContext(phase="api_link_parse", detail=f"error_code={code}")
    if message.lower() in _LINK_SLOTS_FULL_MESSAGES:
        raise E27LinkSlotsFull(message, code, context=context)
    raise E27ProtocolError(f"api_link refused by panel: {message}", context=context)
