"""Tests for framed Hyper-V Socket transport (offline socketpair tests)."""

from __future__ import annotations

import socket
import threading

import pytest

from night_shifts.backends.hyperv_socket import (
    NIGHT_SHIFT_SERVICE_GUID,
    NIGHT_SHIFT_VSOCK_PORT,
    FramedSocketTransport,
    HyperVSocketError,
    encode_frame,
    recv_json,
    send_json,
)


def test_service_guid_matches_ms_vsock_template() -> None:
    assert NIGHT_SHIFT_VSOCK_PORT == 0x4E53
    assert NIGHT_SHIFT_SERVICE_GUID == "00004e53-facb-11e6-bd58-64006a7986d3"


def test_framed_transport_json_round_trip() -> None:
    a, b = socket.socketpair()
    try:
        client = FramedSocketTransport(a)

        def server_echo() -> None:
            req = recv_json(b)
            send_json(b, {"ok": True, "echo": req})

        thread = threading.Thread(target=server_echo, daemon=True)
        thread.start()

        resp = client.request_json({"op": "hello", "args": {"n": 42}})
        thread.join(timeout=5.0)
        assert resp == {"ok": True, "echo": {"op": "hello", "args": {"n": 42}}}
        client.close()
    finally:
        a.close()
        b.close()


def test_encode_frame_rejects_empty_and_oversized() -> None:
    with pytest.raises(HyperVSocketError):
        encode_frame(b"")
    with pytest.raises(HyperVSocketError):
        encode_frame(b"x" * 100, max_frame_bytes=64)


def test_receive_rejects_oversized_frame_before_reading() -> None:
    a, b = socket.socketpair()
    try:
        server = FramedSocketTransport(a, max_frame_bytes=32)
        b.sendall(encode_frame(b"x" * 64, max_frame_bytes=128))
        with pytest.raises(HyperVSocketError, match="outside allowed range"):
            server.receive(timeout_seconds=2.0)
    finally:
        a.close()
        b.close()
