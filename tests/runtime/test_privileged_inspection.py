"""Offline only: no UAC, real VHDX, serial pipe or VM."""
from __future__ import annotations

from pathlib import Path

import pytest

from runtime import privileged_host
from runtime.privileged_turn import INSPECTION_OPERATION, PrivilegedTurn


def test_distinct_grants_are_mutually_exclusive_and_single_use():
    gate = PrivilegedTurn()
    gate.arm(INSPECTION_OPERATION)
    assert gate.armed_operation == INSPECTION_OPERATION
    with gate.turn('head'):
        with pytest.raises(PermissionError):
            gate.claim()
        assert gate.claim(INSPECTION_OPERATION).operation == INSPECTION_OPERATION
        with pytest.raises(PermissionError):
            gate.claim(INSPECTION_OPERATION)
    assert gate.status == 'disabled'
    gate.arm()
    gate.arm(INSPECTION_OPERATION)
    with gate.turn('coding-worker'), pytest.raises(PermissionError):
        gate.claim(INSPECTION_OPERATION)
    assert gate.armed_operation == INSPECTION_OPERATION
    gate.revoke()
    with gate.turn('head'), pytest.raises(PermissionError):
        gate.claim(INSPECTION_OPERATION)


def test_native_inspection_records_guid_before_start_and_checks_connected_pipe():
    script = Path(__file__).resolve().parents[2] / 'night_shifts/backends/hyperv_scripts/maintain_image_copy.ps1'
    text = script.read_text()
    assert text.index('$vmRecord =') < text.index('Start-VM -VM $vm')
    assert text.index('MaintenancePipeSecurity]::Read') < text.index('$pipe.WriteAsync')


def test_v2_progress_label_does_not_probe_or_adopt_legacy_receipts(monkeypatch, tmp_path):
    monkeypatch.setattr(privileged_host, '_bounded_json', lambda path: pytest.fail('no receipt discovery'))
    label = privileged_host._observed_phase(tmp_path / 'AiAgentHyperVInspectionV2', 'a' * 32)
    assert label == 'Inspecting a fresh image copy (VM outcome requires a verified receipt)'
