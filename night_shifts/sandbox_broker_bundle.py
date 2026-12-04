"""Build the reviewable, stdlib-only sandbox broker installation bundle."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import zipfile
from pathlib import Path

from night_shifts.gate_a_install_bundle import _parts, _read_archive

_ROOT = Path(__file__).resolve().parents[1]
_MAX = 64 * 1024 * 1024
_RUNTIME_REQUIRED = {"python.exe", "python314.zip", "python314.dll", "_sqlite3.pyd", "_ctypes.pyd", "sqlite3.dll"}
_SOURCE = (
    "night_shifts/models.py", "night_shifts/sandbox_broker_installed.py", "night_shifts/sandbox_broker_protocol.py",
    "night_shifts/gate_b_files.py", "night_shifts/gate_b_profile.py",
    "night_shifts/storage/__init__.py", "night_shifts/storage/sqlite.py", "night_shifts/backends/hyperv.py",
)
_SCRIPTS = ("preflight", "create", "start", "stop", "pause", "vm_id", "destroy", "status", "list_owned")


def build_bundle(output: Path, python_zip: Path) -> dict[str, str | int]:
    runtime = _read_archive(python_zip)
    if not _RUNTIME_REQUIRED <= runtime.keys():
        raise ValueError("expected the reviewed Windows x64 CPython 3.14 embeddable runtime with SQLite and ctypes")
    files = {f"python/{name}": data for name, data in runtime.items()
             if "/" not in name and (name in _RUNTIME_REQUIRED or name == "LICENSE.txt"
                                     or name.endswith((".dll", ".pyd")))}
    files["python/python314._pth"] = b"python314.zip\n.\n..\\app\n"
    # Do not initialize legacy package roots: those re-export worker and model
    # integrations which have no place in the fixed privileged runtime.
    files["app/night_shifts/__init__.py"] = b""
    files["app/night_shifts/backends/__init__.py"] = b""
    for name in (*_SOURCE, *(f"night_shifts/backends/hyperv_scripts/{s}.ps1" for s in _SCRIPTS)):
        source = _ROOT / name
        if not source.is_file() or source.resolve(strict=True) != source:
            raise ValueError("missing or linked broker source file")
        files[f"app/{name}"] = source.read_bytes()
    if len(files) > 200 or sum(map(len, files.values())) > _MAX:
        raise ValueError("broker bundle exceeds install limits")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        seen: set[str] = set()
        for name, data in sorted(files.items()):
            _parts(name)
            if name.casefold() in seen:
                raise ValueError("duplicate broker bundle member")
            seen.add(name.casefold())
            archive.writestr(zipfile.ZipInfo(name), data)
    payload = buffer.getvalue()
    if len(payload) > _MAX:
        raise ValueError("broker bundle exceeds install limits")
    with output.open("xb") as stream:
        stream.write(payload)
    return {"bundle_path": str(output.absolute()), "bundle_sha256": hashlib.sha256(payload).hexdigest(),
            "entry_count": len(files), "size_bytes": len(payload)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python-zip", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(build_bundle(args.output, args.python_zip)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
