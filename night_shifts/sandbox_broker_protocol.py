"""Gate D1 broker wire contract. No host lifecycle or path lookup happens here.

Requests never name a host path. A start refers to one flat inbox file whose
name is derived from the request ID; the installed broker must copy a held,
verified handle into its private staging directory before attaching any media.
"""

from __future__ import annotations

import json
import re
from typing import IO, Any

INSTALL_NAME = "AiAgentSandbox"
TASK_NAME = r"\AiAgentSandboxBroker"
WORKER_IMAGE_FILENAME = "worker-v2.vhdx"
WORKER_IMAGE_SHA256 = "b4c599b19d72aff24e79ecabd2dd9517ed50be0b06467022c62bbd4ee394a00e"
MAX_REQUEST_BYTES = 16_384
MAX_RECEIPT_BYTES = 65_536
MIN_MEMORY_MB, MAX_MEMORY_MB = 1024, 16384
MIN_CPUS, MAX_CPUS = 1, 8
MAX_ACTIVE_SANDBOXES = 8
MAX_TOTAL_MEMORY_MB = 32768
MAX_TOTAL_CPUS = 16
_SECTOR = 2048
MIN_ISO_BYTES, MAX_ISO_BYTES = 18 * _SECTOR, 64 * 1024**3
_PVD_OFFSET = 16 * _SECTOR
_ID = re.compile(r"[0-9a-f]{32}")
_SHA = re.compile(r"[0-9a-f]{64}")
_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_GUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_REQUEST_FIELDS = {
    "start_vm": {"job_id", "iso_sha256", "memory_mb", "cpus"},
    "destroy_vm": {"sandbox_id"},
    "reconcile": {"job_id"},  # Exact broker-owned job; no global clean-up verb.
    "status": set(),
}
ERROR_CODES = frozenset({
    "invalid_request", "invalid_media", "broker_busy", "lifecycle_unknown", "job_already_registered",
    "sandbox_not_owned", "cleanup_unconfirmed", "internal_error",
})


class SandboxBrokerError(RuntimeError):
    """Invalid broker input, an unconfirmed operation, or a rejected receipt."""


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _integer(value: object, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _object(raw: bytes, maximum: int) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate field")
            result[key] = value
        return result

    def reject_constant(_name: str) -> None:
        raise ValueError("non-JSON constant")

    if not 0 < len(raw) <= maximum:
        raise SandboxBrokerError("broker message outside byte limit")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=reject_constant)
    except (ValueError, RecursionError):
        raise SandboxBrokerError("invalid broker JSON") from None
    if not isinstance(value, dict):
        raise SandboxBrokerError("broker message must be an object")
    return value


def validate_request(payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict) or not _matches(payload.get("request_id"), _ID):
        raise SandboxBrokerError("invalid broker request ID")
    action = payload.get("action")
    if not isinstance(action, str) or action not in _REQUEST_FIELDS:
        raise SandboxBrokerError("invalid broker action")
    allowed = {"request_id", "action"} | _REQUEST_FIELDS[action]
    optional = {"memory_mb", "cpus"} if action == "start_vm" else set()
    if not allowed - optional <= payload.keys() <= allowed:
        raise SandboxBrokerError("invalid broker request fields")
    result = dict(payload)
    if action in ("start_vm", "reconcile") and not _matches(payload["job_id"], _JOB_ID):
        raise SandboxBrokerError("invalid broker job ID")
    if action == "start_vm":
        if not _matches(payload["iso_sha256"], _SHA):
            raise SandboxBrokerError("invalid input ISO digest")
        memory = result.setdefault("memory_mb", 4096)
        cpus = result.setdefault("cpus", 2)
        if not _integer(memory, MIN_MEMORY_MB, MAX_MEMORY_MB) or not _integer(cpus, MIN_CPUS, MAX_CPUS):
            raise SandboxBrokerError("invalid sandbox resource limits")
    if action == "destroy_vm" and not _matches(payload["sandbox_id"], _ID):
        raise SandboxBrokerError("invalid sandbox ID")
    return result


def decode_request(raw: bytes) -> dict[str, Any]:
    return validate_request(_object(raw, MAX_REQUEST_BYTES))


def validate_receipt(payload: object, *, expected_request_id: str, expected_action: str) -> dict[str, Any]:
    if (not isinstance(payload, dict) or not _matches(payload.get("request_id"), _ID)
            or payload["request_id"] != expected_request_id or expected_action not in _REQUEST_FIELDS
            or payload.get("action") != expected_action or type(payload.get("ok")) is not bool):
        raise SandboxBrokerError("invalid or mismatched broker receipt")
    base = {"request_id", "action", "ok"}
    if not payload["ok"]:
        error = payload.get("error_code")
        valid = set(payload) == base | {"error_code"} and isinstance(error, str) and error in ERROR_CODES
    elif expected_action == "start_vm":
        valid = (set(payload) == base | {"sandbox_id", "vm_id"}
                 and _matches(payload.get("sandbox_id"), _ID) and _matches(payload.get("vm_id"), _GUID))
    elif expected_action in ("destroy_vm", "reconcile"):
        valid = set(payload) == base | {"already_absent"} and type(payload.get("already_absent")) is bool
    else:
        required_status = base | {"worker_image_sha256", "active_sandboxes"}
        capacity_keys = {
            "max_active_sandboxes",
            "allocated_memory_mb",
            "max_total_memory_mb",
            "allocated_cpus",
            "max_total_cpus",
        }
        keys = set(payload)
        base_ok = (
            payload.get("worker_image_sha256") == WORKER_IMAGE_SHA256
            and _integer(payload.get("active_sandboxes"), 0, MAX_ACTIVE_SANDBOXES)
        )
        if keys == required_status:
            valid = base_ok
        elif keys == required_status | capacity_keys:
            valid = (
                base_ok
                and _integer(payload.get("max_active_sandboxes"), 1, MAX_ACTIVE_SANDBOXES)
                and _integer(payload.get("allocated_memory_mb"), 0, MAX_TOTAL_MEMORY_MB)
                and _integer(payload.get("max_total_memory_mb"), MIN_MEMORY_MB, MAX_TOTAL_MEMORY_MB)
                and _integer(payload.get("allocated_cpus"), 0, MAX_TOTAL_CPUS)
                and _integer(payload.get("max_total_cpus"), MIN_CPUS, MAX_TOTAL_CPUS)
            )
        else:
            valid = False
    if not valid:
        raise SandboxBrokerError("invalid broker receipt fields")
    return dict(payload)


def decode_receipt(raw: bytes, *, expected_request_id: str, expected_action: str) -> dict[str, Any]:
    return validate_receipt(_object(raw, MAX_RECEIPT_BYTES), expected_request_id=expected_request_id,
                            expected_action=expected_action)


def validate_iso_header(stream: IO[bytes], size: int) -> None:
    """Check the fixed media format on an already-verified local file handle.

    This is an admission check, not an ISO parser or a substitute for file
    identity, sharing, digest, storage quota, and Hyper-V boot-policy checks.
    """
    if not _integer(size, MIN_ISO_BYTES, MAX_ISO_BYTES) or size % _SECTOR:
        raise SandboxBrokerError("input ISO outside byte limit or not sector aligned")
    stream.seek(_PVD_OFFSET)
    pvd = stream.read(_SECTOR)
    if pvd[:7] != b"\x01CD001\x01" or pvd[40:72] != b"NSWORKSPACE".ljust(32, b" "):
        raise SandboxBrokerError("not an NSWORKSPACE primary volume descriptor")
    # Gate B emits a primary descriptor immediately followed by the set
    # terminator. Reject boot records or other descriptor sets instead of
    # letting the untrusted media choose a boot path in the firmware.
    if stream.read(_SECTOR) != b"\xffCD001\x01".ljust(_SECTOR, b"\x00"):
        raise SandboxBrokerError("workspace DVD must have the Gate B nonbootable descriptor layout")
    stream.seek(0)
