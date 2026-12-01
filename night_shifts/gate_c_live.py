"""Operator CLI for Gate C: preview a repo, then run one offline coding VM job."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from night_shifts.backends.hyperv import HyperVConfig, HyperVSandboxController
from night_shifts.backends.hyperv_socket import FramedSocketTransport
from night_shifts.gate_b_git import _git_exe
from night_shifts.gate_b_iso import build_input_iso
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import Profile, load_profile
from night_shifts.gate_b_runner import run_attached_workspace_session, run_workspace_session
from night_shifts.gate_c_agent import make_gate_c_session
from night_shifts.models import SandboxSpec
from night_shifts.storage import SandboxStore

_FIXTURE_TASK = (
    "Fix the bug in calc.py so add returns the sum of the arguments. "
    "Only modify calc.py. Run python -m pytest -q and report its actual result."
)
_FIXTURE_CALC = b"def add(a: int, b: int) -> int:\n    return a - b\n"
_FIXTURE_TEST = b"from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n    assert add(-1, 3) == 2\n"
_SHA = re.compile(r"[0-9a-f]{64}")
_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _fixture(root: Path) -> Path:
    root.mkdir()
    exe = _git_exe()
    env = {k: v for k, v in os.environ.items()
           if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

    def git(*args: str) -> None:
        subprocess.run(
            [str(exe), "-c", f"core.hooksPath={os.devnull}", *args], cwd=root, env=env,
            check=True, capture_output=True, timeout=20,
        )

    git("init", "--template=", "-b", "main")
    (root / "calc.py").write_bytes(_FIXTURE_CALC)
    (root / "test_calc.py").write_bytes(_FIXTURE_TEST)
    (root / ".gitignore").write_bytes(b"__pycache__/\n.pytest_cache/\n")
    git("add", "--", ".gitignore", "calc.py", "test_calc.py")
    git("-c", "user.name=Night Shift Fixture", "-c", "user.email=gatec@example.invalid", "commit", "-m", "fixture")
    return root


def _make_preview(
    args: argparse.Namespace, repo: Path, run_dir: Path,
) -> tuple[Profile, Path, dict[str, Any]]:
    profile_path = run_dir / "profile.json"
    source: dict[str, Any] = {
        "name": "code", "kind": "git", "path": str(repo), "access": "writable",
        "allow_unpublished": args.fixture or args.allow_unpublished,
        "revision": args.revision, "exclude": args.exclude,
    }
    if args.upstream:
        source["upstream"] = args.upstream
    profile_path.write_bytes(canonical({"version": 1, "sources": [source]}))
    profile = load_profile(profile_path)
    preview = build_preview(profile)
    preview_path = run_dir / "preview.json"
    preview_path.write_bytes(canonical(preview))
    return profile, preview_path, preview


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _task(args: argparse.Namespace) -> str:
    if args.task_file is not None:
        with args.task_file.open("rb") as stream:
            raw = stream.read(32 * 1024 + 1)
        if len(raw) > 32 * 1024:
            raise ValueError("task file exceeds 32 KiB")
        return raw.decode("utf-8-sig")
    return args.task if args.task is not None else _FIXTURE_TASK


def _reject_elevated_host() -> None:
    if os.name == "nt":
        import ctypes

        if ctypes.windll.shell32.IsUserAnAdmin():
            raise ValueError("Do not run the model or guest-result parser from an elevated shell.")


def _fixture_check(transport: FramedSocketTransport, python: str) -> bool:
    unchanged = transport.request_json({"op": "read_file", "args": {"source": "code", "path": "test_calc.py"}})
    if (not unchanged.get("ok")
            or unchanged["data"].get("sha256") != hashlib.sha256(_FIXTURE_TEST).hexdigest()):
        return False
    result = transport.request_json(
        {"op": "run_command", "args": {
            "source": "code", "argv": [python, "-m", "pytest", "-q", "test_calc.py"], "timeout_seconds": 30,
        }}, timeout_seconds=40,
    )
    return bool(result.get("ok") and result["data"].get("exit_code") == 0
                and result["data"].get("timed_out") is False)


def _init_model_session(
    args: argparse.Namespace, *, is_fixture: bool,
) -> tuple[str, str, Any]:
    task = _task(args)
    # Config loading reads local provider settings. Do not do it in preview/stage-only mode.
    from llm.providers import PROVIDERS, create_llm_client

    provider = PROVIDERS.get(args.provider)
    if provider is None:
        raise ValueError("provider key is not configured on this host")
    model = args.model or provider.default_model
    if not model:
        raise ValueError("set --model or configure a provider default model")
    try:
        client = create_llm_client(provider, model)
    except Exception:
        raise ValueError("could not initialize the chosen host model client; check provider configuration") from None
    model_session = make_gate_c_session(client=client, task_prompt=task, max_steps=args.max_steps,
                                        deadline_seconds=args.deadline_seconds)

    def session(transport: FramedSocketTransport, hello: dict[str, Any]) -> dict[str, Any]:
        if is_fixture and hello.get("venv_present") is not True:
            raise RuntimeError("fixture requires the worker venv with pytest installed")
        output = model_session(transport, hello)
        if is_fixture and output["status"] == "completed":
            output["fixture_check_passed"] = _fixture_check(transport, "/opt/night-shift/venv/bin/python")
        return output

    return provider.key, model, session


def _run_attach(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    _reject_elevated_host()
    staged_path = args.attach_staged.resolve(strict=True)
    staged = json.loads(staged_path.read_text(encoding="utf-8"))
    profile = load_profile(Path(staged["profile_path"]))
    iso_info = staged["iso_info"]
    is_fixture = bool(staged.get("is_fixture"))
    repo = Path(staged["repo_path"])
    run_dir = Path(staged["run_dir"])
    review_dir = args.review_dir.resolve() if args.review_dir is not None else run_dir / "review"
    if review_dir.exists():
        raise ValueError("review directory must not already exist")
    if not is_fixture and review_dir.is_relative_to(repo):
        raise ValueError("review directory must be outside the target checkout")
    provider_key, model, session = _init_model_session(args, is_fixture=is_fixture)
    result = run_attached_workspace_session(
        job_id=str(staged["job_id"]),
        sandbox_id=str(staged.get("sandbox_id") or staged["job_id"]),
        vm_id=args.vm_id,
        profile=profile,
        iso_info=iso_info,
        review_dir=review_dir,
        session_fn=session,
    )
    output = result.session_output or {}
    patch = result.review_dir / "sources" / "code" / "changes.patch"
    fixture_passed = (not is_fixture or
                      (output.get("fixture_check_passed") is True and patch.is_file() and patch.stat().st_size > 0
                       and (repo / "calc.py").read_bytes() == _FIXTURE_CALC
                       and (repo / "test_calc.py").read_bytes() == _FIXTURE_TEST))
    report = {
        "status": output.get("status", "failed") if fixture_passed else "fixture_not_verified",
        "provider": provider_key, "model": model, "job_id": result.job_id, "vm_id": result.vm_id,
        "preview_sha256": result.preview_sha256, "review_dir": str(result.review_dir),
        "summary_path": str(result.review_dir / "summary.json"), "destroyed": False,
        "teardown_required": True,
    }
    if args.print_patch:
        report["patch_path"] = str(patch) if patch.is_file() else None
    return report, 0 if report["status"] == "completed" else 1


def _run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.attach_staged is not None:
        return _run_attach(args)
    if not args.preview_only and not args.stage_iso:
        _reject_elevated_host()
    root = args.work_root.resolve()
    repo = args.repo.resolve(strict=True) if args.repo is not None else None
    review_override = args.review_dir.resolve() if args.review_dir is not None else None
    if repo is not None and (root.is_relative_to(repo)
                             or (review_override is not None and review_override.is_relative_to(repo))):
        raise ValueError("work and review directories must be outside the target checkout")
    root.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="gate-c-", dir=root))
    if repo is None:
        repo = _fixture(run_dir / "fixture")
    profile, preview_path, preview = _make_preview(args, repo, run_dir)
    digest = str(preview["preview_sha256"])
    if args.preview_only:
        return {
            "status": "preview_ready", "preview_path": str(preview_path), "preview_sha256": digest,
            "provider": args.provider, "model": args.model,
            "total_files": preview["total_files"], "total_bytes": preview["total_bytes"],
            "sources": preview["sources"],
        }, 0
    if args.approve_preview is not None and args.approve_preview != digest:
        raise ValueError(f"preview has changed or does not match approval; review {preview_path} before retrying")
    if args.repo is not None and any(item["sensitive_name_warnings"] for item in preview["sources"]):
        raise ValueError(f"preview contains credential-like paths; inspect {preview_path} and exclude them")

    if args.stage_iso:
        job_id = f"gate-c-{run_dir.name.removeprefix('gate-c-')}"
        iso_dir = run_dir / "iso"
        iso_dir.mkdir(parents=True, exist_ok=True)
        iso_path = iso_dir / f"{job_id}.iso"
        iso_info = build_input_iso(profile, preview_path, digest, iso_path)
        staged_path = run_dir / "staged.json"
        staged_payload = {
            "job_id": job_id, "run_dir": str(run_dir), "repo_path": str(repo),
            "is_fixture": bool(args.fixture), "profile_path": str(run_dir / "profile.json"),
            "preview_path": str(preview_path), "iso_path": str(iso_path), "iso_info": iso_info,
        }
        staged_path.write_text(json.dumps(staged_payload, indent=2), encoding="utf-8")
        return {
            "status": "iso_staged", "staged_path": str(staged_path), "job_id": job_id,
            "iso_path": str(iso_path), "iso_sha256": iso_info["iso_sha256"],
            "preview_sha256": digest, "total_files": iso_info["total_files"],
            "total_bytes": iso_info["total_bytes"],
        }, 0

    review_dir = review_override or run_dir / "review"
    if review_dir.exists():
        raise ValueError("review directory must not already exist")
    worker_vhdx = args.worker_vhdx.resolve(strict=True)
    base_sha = args.worker_sha256 or _sha256_file(worker_vhdx)
    provider_key, model, session = _init_model_session(args, is_fixture=bool(args.fixture))

    config = HyperVConfig(base_image=worker_vhdx, base_image_sha256=base_sha, workspace_root=run_dir / "vms")
    controller = HyperVSandboxController(config, SandboxStore(run_dir / "sandboxes.json"))
    result = run_workspace_session(
        profile=profile, preview_path=preview_path, approved_preview_sha256=digest,
        controller=controller, review_dir=review_dir, iso_dir=run_dir / "iso", session_fn=session,
        spec=SandboxSpec(cpu_count=args.cpus, memory_mb=args.memory_mb, disk_gb=20, network_enabled=False),
    )
    output = result.session_output or {}
    patch = result.review_dir / "sources" / "code" / "changes.patch"
    fixture_passed = (not args.fixture or
                      (output.get("fixture_check_passed") is True and patch.is_file() and patch.stat().st_size > 0
                       and (repo / "calc.py").read_bytes() == _FIXTURE_CALC
                       and (repo / "test_calc.py").read_bytes() == _FIXTURE_TEST))
    report = {
        "status": output.get("status", "failed") if fixture_passed else "fixture_not_verified",
        "provider": provider_key, "model": model, "job_id": result.job_id, "vm_id": result.vm_id,
        "preview_sha256": result.preview_sha256, "review_dir": str(result.review_dir),
        "summary_path": str(result.review_dir / "summary.json"), "destroyed": result.destroyed,
    }
    if args.print_patch:
        # Report a local path, not terminal escape sequences from untrusted guest patch bytes.
        report["patch_path"] = str(patch) if patch.is_file() else None
    return report, 0 if report["status"] == "completed" and result.destroyed else 1


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    workspace = parser.add_mutually_exclusive_group(required=True)
    workspace.add_argument("--repo", type=Path, help="local checkout; snapshot uses committed blobs, not working files")
    workspace.add_argument("--fixture", action="store_true")
    workspace.add_argument("--attach-staged", type=Path, help="staged.json from --stage-iso to attach to an already-booted VM")
    provenance = parser.add_mutually_exclusive_group()
    provenance.add_argument("--upstream", help="local refs/remotes/... ref; no fetch is performed")
    provenance.add_argument("--allow-unpublished", action="store_true")
    parser.add_argument("--revision", default="HEAD", help="HEAD or a full commit ID")
    parser.add_argument("--exclude", action="append", default=[], help="repeatable Gate B path glob")
    approval = parser.add_mutually_exclusive_group()
    approval.add_argument("--preview-only", action="store_true", help="write the manifest without booting or calling a model")
    approval.add_argument("--approve-preview", help="SHA-256 from a review of this exact workspace preview")
    parser.add_argument("--stage-iso", action="store_true", help="build the verified input ISO without starting Hyper-V")
    parser.add_argument("--vm-id", help="running VM GUID for --attach-staged")
    task = parser.add_mutually_exclusive_group()
    task.add_argument("--task")
    task.add_argument("--task-file", type=Path)
    parser.add_argument("--provider", help="host provider key (workspace snippets may be sent to this provider)")
    parser.add_argument("--model")
    parser.add_argument("--worker-vhdx", type=Path, default=Path(r"D:\NightShift\worker-v1\worker-v1.vhdx"))
    parser.add_argument("--worker-sha256", help="trusted worker-image digest; required for a real repo run")
    parser.add_argument("--work-root", type=Path, default=Path(r"D:\NightShift\gate-c-runs"))
    parser.add_argument("--review-dir", type=Path)
    parser.add_argument("--max-steps", type=int, default=24)
    parser.add_argument("--deadline-seconds", type=float, default=600)
    parser.add_argument("--memory-mb", type=int, default=4096)
    parser.add_argument("--cpus", type=int, default=2)
    parser.add_argument("--print-patch", action="store_true", help="include the patch path in the JSON report")
    args = parser.parse_args(argv)
    if args.attach_staged is not None:
        if not args.vm_id or not _GUID.fullmatch(args.vm_id):
            parser.error("--attach-staged requires a valid --vm-id GUID")
        if not args.provider:
            parser.error("--attach-staged requires --provider")
        if args.stage_iso or args.preview_only:
            parser.error("--attach-staged cannot be combined with --stage-iso or --preview-only")
        return args
    if args.vm_id is not None:
        parser.error("--vm-id is only valid with --attach-staged")
    if args.stage_iso and args.preview_only:
        parser.error("--stage-iso cannot be combined with --preview-only")
    if args.fixture and (args.upstream or args.approve_preview or args.revision != "HEAD" or args.exclude):
        parser.error("fixture generates its own committed snapshot; provenance, exclusions and approval are for --repo")
    if args.repo and not (args.upstream or args.allow_unpublished):
        parser.error("--repo requires --upstream or explicit --allow-unpublished")
    if args.stage_iso:
        if args.repo and not args.approve_preview:
            parser.error("--stage-iso for --repo requires --approve-preview")
    elif not args.preview_only:
        if not args.provider:
            parser.error("a live run requires --provider")
        if args.repo and not (args.approve_preview and args.worker_sha256 and (args.task or args.task_file)):
            parser.error("a real repo run requires --approve-preview, --worker-sha256, and --task or --task-file")
    for option, value in (("--approve-preview", args.approve_preview), ("--worker-sha256", args.worker_sha256)):
        if value is not None and not _SHA.fullmatch(value):
            parser.error(f"{option} must be 64 lowercase hexadecimal digits")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        report, code = _run(args)
    except Exception as exc:
        print(f"Gate C failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
