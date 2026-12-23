"""Offline broker integration and install bundle checks; no real task or VM actions."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from night_shifts.models import SandboxRecord, SandboxSpec, SandboxStatus
from night_shifts.sandbox_broker_bundle import build_bundle
from night_shifts.sandbox_broker_client import (
    BrokerOutcomeUnknown,
    BrokerRejected,
    BrokerWorkspaceController,
    SandboxBrokerClient,
)
from night_shifts.sandbox_broker_installed import process_pending_requests
from night_shifts.sandbox_broker_protocol import MIN_ISO_BYTES
from night_shifts.storage import SandboxStore

_VM_ID = "01234567-abcd-4000-8123-001122334455"


class FakeController:
    def __init__(self, store: SandboxStore) -> None:
        self.store = store
        self.events: list[tuple[str, str]] = []
        self.media: Path | None = None
        self.fail_create = False
        self.fail_start = False
        self.fail_destroy = False

    def create(self, *, job_id: str, spec: SandboxSpec, input_iso: Path | None = None) -> SandboxRecord:
        assert not spec.network_enabled and spec.disk_gb == 20
        assert input_iso is not None and input_iso.parent.name == "media" and input_iso.is_file()
        self.media = input_iso
        self.events.append(("create", job_id))
        record = SandboxRecord(job_id, "hyperv", spec)
        self.store.create(record)
        if self.fail_create:
            raise RuntimeError("example private diagnostic")
        return record

    def start(self, record: SandboxRecord) -> None:
        self.events.append(("start", record.job_id))
        if self.fail_start:
            raise RuntimeError("example private diagnostic")

    def vm_id(self, record: SandboxRecord) -> str:
        return _VM_ID

    def destroy(self, record: SandboxRecord) -> None:
        self.events.append(("destroy", record.job_id))
        if self.fail_destroy:
            raise RuntimeError("example private diagnostic")
        record.status = SandboxStatus.DESTROYED
        self.store.update(record)


def _setup(tmp_path: Path) -> tuple[Path, Path, SandboxBrokerClient, FakeController]:
    root = tmp_path / "broker"
    root.mkdir()
    for name in ("requests", "receipts", "state", "media"):
        (root / name).mkdir()
    store = SandboxStore(root / "state/sandboxes.sqlite3")
    controller = FakeController(store)

    def trigger() -> None:
        process_pending_requests(root, controller, store)

    client = SandboxBrokerClient(root, trigger_fn=trigger, poll_interval=0.002, timeout_seconds=3)
    image = bytearray(MIN_ISO_BYTES)
    image[32768:32775] = b"\x01CD001\x01"
    image[32808:32840] = b"NSWORKSPACE".ljust(32, b" ")
    image[34816:34823] = b"\xffCD001\x01"
    iso = tmp_path / "input.iso"
    iso.write_bytes(image)
    return root, iso, client, controller


def test_round_trip_private_media_one_slot_and_idempotent_destroy(tmp_path: Path) -> None:
    root, iso, client, controller = _setup(tmp_path)
    adapter = BrokerWorkspaceController(client)
    assert client.is_installed() and client.status()["active_sandboxes"] == 0
    record = adapter.create(job_id="job-one", spec=SandboxSpec(), input_iso=iso)
    adapter.start(record)
    assert adapter.vm_id(record) == _VM_ID
    assert client.status()["active_sandboxes"] == 1
    assert controller.media is not None and controller.media.read_bytes() == iso.read_bytes()
    assert list((root / "requests").iterdir()) == []
    with pytest.raises(BrokerRejected, match="broker_busy"):
        client.start_vm("job-two", iso)
    with pytest.raises(BrokerRejected, match="sandbox_not_owned"):
        client.destroy_vm("e" * 32)
    adapter.destroy(record)
    assert client.destroy_vm(record.sandbox_id)["already_absent"]
    assert client.status()["active_sandboxes"] == 0
    assert not controller.media.exists() and iso.is_file()
    assert controller.events == [("create", "job-one"), ("start", "job-one"), ("destroy", "job-one")]


@pytest.mark.parametrize("failure", ["fail_create", "fail_start"])
def test_unknown_never_reexecutes_and_requires_exact_job_recovery(tmp_path: Path, failure: str) -> None:
    root, iso, client, controller = _setup(tmp_path)
    setattr(controller, failure, True)
    with pytest.raises(BrokerOutcomeUnknown) as raised:
        client.start_vm("uncertain", iso)
    first_id = raised.value.request_id
    receipt = root / "receipts" / f"{first_id}.json"
    assert json.loads(receipt.read_bytes())["error_code"] == "lifecycle_unknown"
    assert "private diagnostic" not in receipt.read_text(encoding="ascii")
    # Simulate a missing receipt after a durable action claim. The original
    # inbox message cannot trigger the action again on the next activation.
    receipt.unlink()
    process_pending_requests(root, controller, controller.store)
    assert json.loads(receipt.read_bytes())["error_code"] == "lifecycle_unknown"
    with pytest.raises(BrokerRejected, match="job_already_registered"):
        client.start_vm("uncertain", iso)
    with pytest.raises(BrokerRejected, match="broker_busy"):
        client.start_vm("other", iso)
    assert client.reconcile("different-job")["already_absent"]
    assert client.status()["active_sandboxes"] == 1
    assert not client.reconcile("uncertain")["already_absent"]
    assert client.status()["active_sandboxes"] == 0
    assert [e for e in controller.events if e[0] == "create"] == [("create", "uncertain")]
    assert [e for e in controller.events if e[0] == "destroy"] == [("destroy", "uncertain")]
    with pytest.raises(BrokerRejected, match="job_already_registered"):
        client.start_vm("different-job", iso)  # Tombstone fenced a delayed request.


def test_failed_destroy_keeps_slot_until_reconciled(tmp_path: Path) -> None:
    _, iso, client, controller = _setup(tmp_path)
    started = client.start_vm("job-one", iso)
    controller.fail_destroy = True
    with pytest.raises(BrokerOutcomeUnknown):
        client.destroy_vm(started["sandbox_id"])
    assert client.status()["active_sandboxes"] == 1
    controller.fail_destroy = False
    client.reconcile("job-one")
    assert client.status()["active_sandboxes"] == 0


def test_malformed_or_linked_input_does_not_block_next_request(tmp_path: Path) -> None:
    root, iso, client, controller = _setup(tmp_path)
    inbox = root / "requests"
    (inbox / ("1" * 32 + ".json")).write_text("{Not JSON", encoding="ascii")
    link_id = "0" * 32
    request = {"request_id": link_id, "action": "start_vm", "job_id": "linked",
               "iso_sha256": hashlib.sha256(iso.read_bytes()).hexdigest()}
    (inbox / f"{link_id}.json").write_text(json.dumps(request), encoding="ascii")
    os.link(iso, inbox / f"{link_id}.iso")
    assert client.status()["active_sandboxes"] == 0
    assert json.loads((root / f"receipts/{link_id}.json").read_bytes())["error_code"] == "invalid_media"
    assert controller.events == [] and iso.is_file()


@pytest.mark.slow
@pytest.mark.integration
def test_builds_importable_minimal_bundle(tmp_path: Path) -> None:
    python_zip = tmp_path / "python.zip"
    with zipfile.ZipFile(python_zip, "w") as archive:
        for name in ("python.exe", "python314.zip", "python314.dll", "_sqlite3.pyd", "_ctypes.pyd", "sqlite3.dll",
                     "python314._pth", "ignored.py"):
            archive.writestr(name, b"fixture")
    out = tmp_path / "broker.zip"
    result = build_bundle(out, python_zip)
    assert result["bundle_sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    target = tmp_path / "bundle"
    with zipfile.ZipFile(out) as archive:
        names = archive.namelist()
        assert "app/night_shifts/backends/hyperv_scripts/list_owned.ps1" in names
        assert all(".." not in name and "llm/" not in name and not name.endswith("ignored.py") for name in names)
        assert archive.read("python/python314._pth") == b"python314.zip\n.\n..\\app\n"
        archive.extractall(target)
    # Verify the minimal Python package closure with the test interpreter's
    # stdlib only; the synthetic ZIP's Python binaries are not executed.
    call = subprocess.run([sys.executable, "-I", "-S", "-B", "-c",
                           "import sys; sys.path.insert(0, sys.argv[1]); import night_shifts.sandbox_broker_installed",
                           str(target / "app")], cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert call.returncode == 0, call.stderr


@pytest.mark.slow
@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell parser")
def test_installer_parses_without_running_or_installing(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[2] / "scripts/install_sandbox_broker_task.ps1"
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    call = subprocess.run([str(exe), "-NoProfile", "-NonInteractive", "-Command",
                           "$errors=$null; $tokens=$null; "
                           "[System.Management.Automation.Language.Parser]::ParseFile($env:INSTALLER_SOURCE, "
                           "[ref]$tokens, [ref]$errors) | Out-Null; if ($errors.Count) { $errors; exit 1 }"],
                          env={**os.environ, "INSTALLER_SOURCE": str(script)}, cwd=tmp_path,
                          capture_output=True, text=True, timeout=15)
    assert call.returncode == 0, call.stdout + call.stderr
