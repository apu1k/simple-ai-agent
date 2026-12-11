"""Gate D1 wire admission tests, with no privileged calls or native dependencies."""

import io
import json

import pytest

from night_shifts.sandbox_broker_protocol import (
    MAX_ISO_BYTES,
    MAX_REQUEST_BYTES,
    MIN_ISO_BYTES,
    WORKER_IMAGE_SHA256,
    SandboxBrokerError,
    decode_receipt,
    decode_request,
    validate_iso_header,
    validate_request,
)

_REQUEST_ID = "a" * 32
_START = {"request_id": _REQUEST_ID, "action": "start_vm", "job_id": "sbx-1", "iso_sha256": "b" * 64}


def test_start_validation_does_not_accept_arbitrary_paths_or_infer_mutable_fields() -> None:
    validated = decode_request(json.dumps(_START).encode())
    assert validated == {**_START, "memory_mb": 4096, "cpus": 2}
    assert "memory_mb" not in _START and "cpus" not in _START


@pytest.mark.parametrize("extra", [
    {"iso_path": r"C:\\arbitrary.iso"}, {"network_enabled": False}, {"memory_mb": True}, {"memory_mb": 16385},
    {"cpus": 9}, {"cpus": False}, {"action": []}, {"request_id": "../request"}, {"iso_sha256": "0" * 63},
    {"job_id": "../job"},
])
def test_rejects_invalid_start_fields(extra: dict) -> None:
    with pytest.raises(SandboxBrokerError):
        validate_request({**_START, **extra})


def test_rejects_duplicate_keys_and_oversized_json() -> None:
    with pytest.raises(SandboxBrokerError, match="JSON"):
        decode_request(b'{"action":"status","action":"start_vm"}')
    with pytest.raises(SandboxBrokerError, match="byte limit"):
        decode_request(b" " * (MAX_REQUEST_BYTES + 1))


def test_validate_fixed_lifecycle_verbs_without_global_reconcile() -> None:
    for action, fields in (
        ("status", {}), ("destroy_vm", {"sandbox_id": "c" * 32}), ("reconcile", {"job_id": "sbx-1"}),
    ):
        wire = {"request_id": _REQUEST_ID, "action": action, **fields}
        assert validate_request(wire) == wire
    with pytest.raises(SandboxBrokerError):
        validate_request({"request_id": _REQUEST_ID, "action": "reconcile"})


def test_receipt_is_bound_to_request_and_has_no_arbitrary_diagnostics() -> None:
    receipt = {"request_id": _REQUEST_ID, "action": "status", "ok": True,
               "worker_image_sha256": WORKER_IMAGE_SHA256, "active_sandboxes": 0}

    def read(value: dict, *, action: str = "status", request_id: str = _REQUEST_ID) -> dict:
        return decode_receipt(json.dumps(value).encode(), expected_request_id=request_id, expected_action=action)

    assert read(receipt) == receipt
    with pytest.raises(SandboxBrokerError, match="mismatched"):
        read(receipt, action="start_vm")
    with pytest.raises(SandboxBrokerError, match="mismatched"):
        read(receipt, request_id="e" * 32)
    with pytest.raises(SandboxBrokerError, match="fields"):
        read({**receipt, "diagnostics": "raw host output"})
    multi_vm_receipt = {
        **receipt,
        "active_sandboxes": 3,
        "max_active_sandboxes": 3,
        "allocated_memory_mb": 12288,
        "max_total_memory_mb": 12288,
        "allocated_cpus": 6,
        "max_total_cpus": 8,
    }
    assert read(multi_vm_receipt) == multi_vm_receipt
    with pytest.raises(SandboxBrokerError, match="fields"):
        read({**receipt, "max_active_sandboxes": 3})  # partial capacity block rejected
    with pytest.raises(SandboxBrokerError, match="fields"):
        read({**multi_vm_receipt, "active_sandboxes": 9})  # exceeds hard ceiling
    assert read({"request_id": _REQUEST_ID, "action": "status", "ok": False,
                 "error_code": "lifecycle_unknown"})["ok"] is False


def test_iso_header_checks_only_the_held_stream() -> None:
    image = bytearray(MIN_ISO_BYTES)
    offset = 16 * 2048
    image[offset:offset + 7] = b"\x01CD001\x01"
    image[offset + 40:offset + 72] = b"NSWORKSPACE".ljust(32, b" ")
    image[offset + 2048:offset + 2055] = b"\xffCD001\x01"
    media = io.BytesIO(image)
    validate_iso_header(media, len(image))
    assert media.tell() == 0
    with pytest.raises(SandboxBrokerError, match="byte limit"):
        validate_iso_header(media, MAX_ISO_BYTES + 1)
    image[offset + 2048] = 0  # Boot record instead of the descriptor terminator.
    with pytest.raises(SandboxBrokerError, match="nonbootable"):
        validate_iso_header(io.BytesIO(image), len(image))
    image[offset + 2048] = 255
    image[offset + 51] = ord("X")
    with pytest.raises(SandboxBrokerError, match="NSWORKSPACE"):
        validate_iso_header(io.BytesIO(image), len(image))
