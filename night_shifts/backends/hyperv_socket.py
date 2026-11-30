"""Framed Hyper-V Socket (AF_HYPERV <-> Linux AF_VSOCK) host transport.

Provides an offline, VM-GUID-bound binary/JSON channel between the Windows host
and a Linux guest without network adapters, virtual switches, or COM1 named
pipes.
"""

from __future__ import annotations

import json
import socket
import struct
import time
import uuid
from typing import Any

# Microsoft Linux VSOCK service GUID template: {PORT-facb-11e6-bd58-64006a7986d3}
# Port 0x00004E53 (20051, ASCII "NS" for Night Shift).
NIGHT_SHIFT_VSOCK_PORT = 0x4E53
NIGHT_SHIFT_SERVICE_GUID = f"{NIGHT_SHIFT_VSOCK_PORT:08x}-facb-11e6-bd58-64006a7986d3"

_HEADER = struct.Struct(">I")
DEFAULT_MAX_FRAME_BYTES = 16 * 1024 * 1024  # 16 MiB


class HyperVSocketError(RuntimeError):
    """Raised when Hyper-V socket framing or connection fails."""


def encode_frame(payload: bytes, *, max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES) -> bytes:
    """Wrap raw payload bytes in a 4-byte big-endian length prefix."""
    if not payload or len(payload) > max_frame_bytes:
        raise HyperVSocketError(
            f"frame size {len(payload)} out of allowed range (1..{max_frame_bytes})"
        )
    return _HEADER.pack(len(payload)) + payload


def recv_exact(sock: socket.socket, count: int) -> bytes:
    """Read exactly ``count`` bytes or raise ``HyperVSocketError`` on EOF."""
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise HyperVSocketError("socket closed unexpectedly while reading frame")
        buf.extend(chunk)
    return bytes(buf)


def send_frame(
    sock: socket.socket,
    payload: bytes,
    *,
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> None:
    """Send one length-prefixed frame completely."""
    sock.sendall(encode_frame(payload, max_frame_bytes=max_frame_bytes))


def recv_frame(
    sock: socket.socket,
    *,
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> bytes:
    """Receive one length-prefixed frame, enforcing ``max_frame_bytes`` before reading."""
    header = recv_exact(sock, _HEADER.size)
    (length,) = _HEADER.unpack(header)
    if length == 0 or length > max_frame_bytes:
        raise HyperVSocketError(
            f"incoming frame length {length} outside allowed range (1..{max_frame_bytes})"
        )
    return recv_exact(sock, length)


def send_json(
    sock: socket.socket,
    message: dict[str, Any],
    *,
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> None:
    """Encode a JSON object as UTF-8 and send it as one framed message."""
    raw = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    send_frame(sock, raw, max_frame_bytes=max_frame_bytes)


def recv_json(
    sock: socket.socket,
    *,
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> dict[str, Any]:
    """Receive one framed UTF-8 JSON object."""
    raw = recv_frame(sock, max_frame_bytes=max_frame_bytes)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HyperVSocketError("incoming frame is not valid UTF-8 JSON") from exc
    if not isinstance(parsed, dict):
        raise HyperVSocketError("incoming JSON frame must be an object")
    return parsed


class FramedSocketTransport:
    """Length-prefixed frame transport over an already-connected socket."""

    def __init__(
        self,
        sock: socket.socket,
        *,
        max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
    ) -> None:
        self._sock = sock
        self._max_frame_bytes = max_frame_bytes
        self._closed = False

    def send(self, frame: bytes, *, timeout_seconds: float = 30.0) -> None:
        self._require_open()
        self._sock.settimeout(timeout_seconds)
        try:
            send_frame(self._sock, frame, max_frame_bytes=self._max_frame_bytes)
        except OSError as exc:
            raise HyperVSocketError(f"socket send failed: {exc}") from exc

    def receive(
        self,
        *,
        max_bytes: int | None = None,
        timeout_seconds: float = 30.0,
    ) -> bytes:
        self._require_open()
        limit = self._max_frame_bytes if max_bytes is None else min(max_bytes, self._max_frame_bytes)
        self._sock.settimeout(timeout_seconds)
        try:
            return recv_frame(self._sock, max_frame_bytes=limit)
        except OSError as exc:
            raise HyperVSocketError(f"socket receive failed: {exc}") from exc

    def request_json(
        self,
        message: dict[str, Any],
        *,
        timeout_seconds: float = 60.0,
    ) -> dict[str, Any]:
        """Send one JSON request and return the JSON response object."""
        self._require_open()
        self._sock.settimeout(timeout_seconds)
        try:
            send_json(self._sock, message, max_frame_bytes=self._max_frame_bytes)
            return recv_json(self._sock, max_frame_bytes=self._max_frame_bytes)
        except OSError as exc:
            raise HyperVSocketError(f"socket JSON exchange failed: {exc}") from exc

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._sock.close()
            except OSError:
                pass

    def _require_open(self) -> None:
        if self._closed:
            raise HyperVSocketError("transport is closed")


def connect_hyperv_socket(
    vm_id: str,
    *,
    service_guid: str = NIGHT_SHIFT_SERVICE_GUID,
    timeout_seconds: float = 60.0,
    retry_interval_seconds: float = 0.5,
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> FramedSocketTransport:
    """Connect from Windows to a listening Linux AF_VSOCK service in ``vm_id``.

    Retries until ``timeout_seconds`` elapses so the host can call this right
    after ``Start-VM`` while the guest finishes booting.
    """
    af_hyperv = getattr(socket, "AF_HYPERV", None)
    hv_proto = getattr(socket, "HV_PROTOCOL_RAW", None)
    if af_hyperv is None or hv_proto is None:
        raise HyperVSocketError("AF_HYPERV is not supported by this Python runtime")

    normalized_vm = str(uuid.UUID(vm_id))
    normalized_svc = str(uuid.UUID(service_guid))
    deadline = time.monotonic() + timeout_seconds
    last_error: OSError | None = None

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            detail = f": {last_error}" if last_error is not None else ""
            raise HyperVSocketError(
                f"timed out connecting to VM {normalized_vm} on {normalized_svc}{detail}"
            )
        sock = socket.socket(af_hyperv, socket.SOCK_STREAM, hv_proto)
        try:
            sock.settimeout(min(remaining, 2.0))
            sock.connect((normalized_vm, normalized_svc))
            return FramedSocketTransport(sock, max_frame_bytes=max_frame_bytes)
        except OSError as exc:
            last_error = exc
            try:
                sock.close()
            except OSError:
                pass
            sleep_for = min(retry_interval_seconds, max(0.0, deadline - time.monotonic()))
            if sleep_for > 0:
                time.sleep(sleep_for)
