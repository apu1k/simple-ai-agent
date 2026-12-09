"""Static checks for the retained Hyper-V maintenance script; no VM operations."""
from __future__ import annotations

from pathlib import Path


def test_native_scripts_never_mount_or_start_the_source_and_bound_serial():
    scripts = Path(__file__).resolve().parents[2] / 'night_shifts/backends/hyperv_scripts'
    source = (scripts / 'maintain_image_copy.ps1').read_text()
    assert 'Mount-VHD' not in source and 'Remove-Item' not in source
    assert "[System.IO.File]::Open($SourceDisk, 'Open', 'Read', 'Read')" in source
    assert '$sourceLock.CopyTo($destination)' in source
    assert '$data.Length -gt 32768' in source and '$pending.Wait($remaining)' in source
    assert '-BootOrder $boot' in source and 'Assert-Owned $owned' in source
