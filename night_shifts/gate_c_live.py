"""Operator CLI for Gate C: preview a workspace, then run one offline coding VM job."""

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
from night_shifts.gate_b_runner import GateBRunResult, run_attached_workspace_session, run_workspace_session
from night_shifts.gate_c_agent import (
    DEFAULT_COMPACT_TRIGGER_BYTES,
    DEFAULT_DEADLINE_SECONDS,
    DEFAULT_KEEP_RECENT_STEPS,
    DEFAULT_MAX_STEPS,
    DEFAULT_MAX_TOOL_CALLS,
    make_gate_c_session,
)
from night_shifts.models import SandboxSpec
from night_shifts.sandbox_broker_client import BrokerWorkspaceController, SandboxBrokerClient
from night_shifts.sandbox_broker_protocol import WORKER_IMAGE_SHA256
from night_shifts.storage import SandboxStore

_DEFAULT_WORKER = Path(r"D:\NightShift\worker-v2\worker-v2.vhdx")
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


def _source_paths(profile: Profile) -> list[Path]:
    # Resolve for host output checks only. The snapshotter still uses the original
    # profile paths so it can reject links/reparse points rather than follow them.
    return [source.path.resolve(strict=True) for source in profile.sources]


def _check_output_paths(sources: list[Path], work: Path, review: Path | None) -> None:
    for source in sources:
        if work.is_relative_to(source):
            raise ValueError("work directory must be outside every workspace source")
        if review is not None and (review.is_relative_to(source) or source.is_relative_to(review)):
            raise ValueError("review directory must not overlap any workspace source")


def _make_preview(
    args: argparse.Namespace, repo: Path | None, run_dir: Path, profile: Profile | None,
) -> tuple[Profile, Path, dict[str, Any]]:
    profile_path = run_dir / "profile.json"
    if profile is None:
        assert repo is not None
        source: dict[str, Any] = {
            "name": "code", "kind": "git", "path": str(repo), "access": "writable",
            "allow_unpublished": args.fixture or args.allow_unpublished,
            "revision": "HEAD" if args.revision is None else args.revision, "exclude": args.exclude,
        }
        if args.upstream:
            source["upstream"] = args.upstream
        profile_path.write_bytes(canonical({"version": 1, "sources": [source]}))
        profile = load_profile(profile_path)
    else:
        sources = []
        for item in profile.sources:
            source = {
                "name": item.name, "kind": item.kind, "path": str(item.path), "access": item.access,
                "include": item.include, "exclude": item.exclude,
            }
            if item.kind == "git":
                source.update(revision=item.revision, upstream=item.upstream, allow_unpublished=item.allow_unpublished)
            sources.append(source)
        profile_path.write_bytes(canonical({"version": 1, "max_bytes": profile.max_bytes, "sources": sources}))
    preview = build_preview(profile)
    preview_path = run_dir / "preview.json"
    preview_path.write_bytes(canonical(preview))
    return profile, preview_path, preview


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _task(args: argparse.Namespace, *, is_fixture: bool) -> str:
    if args.task_file is not None:
        with args.task_file.open("rb") as stream:
            raw = stream.read(32 * 1024 + 1)
        if len(raw) > 32 * 1024:
            raise ValueError("task file exceeds 32 KiB")
        return raw.decode("utf-8-sig")
    if args.task is not None:
        return args.task
    if is_fixture:
        return _FIXTURE_TASK
    raise ValueError("a real workspace run requires --task or --task-file")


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
    task = _task(args, is_fixture=is_fixture)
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
    model_session = make_gate_c_session(
        client=client, task_prompt=task, max_steps=args.max_steps, max_tool_calls=args.max_tool_calls,
        deadline_seconds=args.deadline_seconds, compact_trigger_bytes=args.compact_trigger_kb * 1024,
        keep_recent_steps=args.keep_recent_steps,
    )

    def session(transport: FramedSocketTransport, hello: dict[str, Any]) -> dict[str, Any]:
        if is_fixture and hello.get("venv_present") is not True:
            raise RuntimeError("fixture requires the worker venv with pytest installed")
        output = model_session(transport, hello)
        if is_fixture and output["status"] == "completed":
            output["fixture_check_passed"] = _fixture_check(transport, "/opt/night-shift/venv/bin/python")
        return output

    return provider.key, model, session


def _job_report(
    result: GateBRunResult, profile: Profile, *, provider: str, model: str, print_patch: bool,
    fixture_repo: Path | None, attached: bool,
) -> tuple[dict[str, Any], int]:
    output = result.session_output or {}
    patches = {}
    for source in profile.sources:
        if source.kind == "git" and source.access == "writable":
            path = result.review_dir / "sources" / source.name / "changes.patch"
            if path.is_file():
                patches[source.name] = path
    fixture_passed = True
    if fixture_repo is not None:
        patch = patches.get("code")
        fixture_passed = (
            output.get("fixture_check_passed") is True and patch is not None and patch.stat().st_size > 0
            and (fixture_repo / "calc.py").read_bytes() == _FIXTURE_CALC
            and (fixture_repo / "test_calc.py").read_bytes() == _FIXTURE_TEST
        )
    report = {
        "status": output.get("status", "failed") if fixture_passed else "fixture_not_verified",
        "provider": provider, "model": model, "job_id": result.job_id, "vm_id": result.vm_id,
        "preview_sha256": result.preview_sha256, "review_dir": str(result.review_dir),
        "summary_path": str(result.review_dir / "summary.json"), "destroyed": result.destroyed,
    }
    if attached:
        report["teardown_required"] = True
    if print_patch:
        # Report local paths, not untrusted patch contents on the terminal.
        primary = patches.get("code") or (next(iter(patches.values())) if len(patches) == 1 else None)
        report["patch_path"] = str(primary) if primary is not None else None
        report["patch_paths"] = {name: str(path) for name, path in patches.items()}
    return report, 0 if report["status"] == "completed" and (attached or result.destroyed) else 1


def _run_attach(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    _reject_elevated_host()
    staged_path = args.attach_staged.resolve(strict=True)
    staged = json.loads(staged_path.read_text(encoding="utf-8"))
    profile = load_profile(Path(staged["profile_path"]))
    iso_info = staged["iso_info"]
    is_fixture = staged.get("is_fixture") is True
    sources = _source_paths(profile)
    repo = Path(staged["repo_path"]).resolve(strict=True) if staged.get("repo_path") is not None else None
    if "source_paths" in staged:
        if staged["source_paths"] != [str(source) for source in sources]:
            raise ValueError("staged source paths do not match the saved workspace profile")
    elif sources != [repo]:
        raise ValueError("legacy staged repo path does not match the saved workspace profile")
    if is_fixture and (repo is None or sources != [repo]):
        raise ValueError("fixture staging must identify its host fixture repository")
    if args.approve_preview is not None and iso_info["preview_sha256"] != args.approve_preview:
        raise ValueError("approval does not match the staged preview")
    run_dir = Path(staged["run_dir"]).resolve(strict=True)
    review_dir = (args.review_dir if args.review_dir is not None else run_dir / "review").resolve()
    _check_output_paths(sources, run_dir, review_dir)
    if review_dir.exists():
        raise ValueError("review directory must not already exist")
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
    return _job_report(result, profile, provider=provider_key, model=model, print_patch=args.print_patch,
                       fixture_repo=repo if is_fixture else None, attached=True)


def _run(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.attach_staged is not None:
        return _run_attach(args)
    if not args.preview_only and not args.stage_iso:
        _reject_elevated_host()
    root = args.work_root.resolve()
    repo = args.repo.resolve(strict=True) if args.repo is not None else None
    review_override = args.review_dir.resolve() if args.review_dir is not None else None
    loaded = load_profile(args.profile.resolve(strict=True)) if args.profile is not None else None
    source_paths = _source_paths(loaded) if loaded is not None else ([] if repo is None else [repo])
    _check_output_paths(source_paths, root, review_override)
    root.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="gate-c-", dir=root))
    if args.fixture:
        repo = _fixture(run_dir / "fixture")
        source_paths = [repo.resolve(strict=True)]
    review_dir = (review_override or run_dir / "review").resolve()
    _check_output_paths(source_paths, run_dir, review_dir)
    profile, preview_path, preview = _make_preview(args, repo, run_dir, loaded)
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
    if not args.fixture and any(item["sensitive_name_warnings"] for item in preview["sources"]):
        raise ValueError(f"preview contains credential-like paths; inspect {preview_path} and exclude them")

    if args.stage_iso:
        job_id = f"gate-c-{run_dir.name.removeprefix('gate-c-')}"
        iso_dir = run_dir / "iso"
        iso_dir.mkdir(parents=True, exist_ok=True)
        iso_path = iso_dir / f"{job_id}.iso"
        iso_info = build_input_iso(profile, preview_path, digest, iso_path)
        staged_path = run_dir / "staged.json"
        staged_payload = {
            "job_id": job_id, "run_dir": str(run_dir), "source_paths": [str(path) for path in source_paths],
            "is_fixture": bool(args.fixture), "profile_path": str(run_dir / "profile.json"),
            "preview_path": str(preview_path), "iso_path": str(iso_path), "iso_info": iso_info,
        }
        if repo is not None:
            staged_payload["repo_path"] = str(repo)
        staged_path.write_text(json.dumps(staged_payload, indent=2), encoding="utf-8")
        return {
            "status": "iso_staged", "staged_path": str(staged_path), "job_id": job_id,
            "iso_path": str(iso_path), "iso_sha256": iso_info["iso_sha256"],
            "preview_sha256": digest, "total_files": iso_info["total_files"],
            "total_bytes": iso_info["total_bytes"],
        }, 0

    if review_dir.exists():
        raise ValueError("review directory must not already exist")
    controller: BrokerWorkspaceController | HyperVSandboxController
    if args.use_broker:
        broker = SandboxBrokerClient()
        if not broker.is_installed():
            raise ValueError("the fixed sandbox broker is not installed")
        controller = BrokerWorkspaceController(broker)
    else:
        worker_vhdx = args.worker_vhdx.resolve(strict=True)
        base_sha = args.worker_sha256 or _sha256_file(worker_vhdx)
        config = HyperVConfig(base_image=worker_vhdx, base_image_sha256=base_sha, workspace_root=run_dir / "vms")
        controller = HyperVSandboxController(config, SandboxStore(run_dir / "sandboxes.json"))
    provider_key, model, session = _init_model_session(args, is_fixture=bool(args.fixture))
    result = run_workspace_session(
        profile=profile, preview_path=preview_path, approved_preview_sha256=digest,
        controller=controller, review_dir=review_dir, iso_dir=run_dir / "iso", session_fn=session,
        spec=SandboxSpec(cpu_count=args.cpus, memory_mb=args.memory_mb, disk_gb=20, network_enabled=False),
    )
    return _job_report(result, profile, provider=provider_key, model=model, print_patch=args.print_patch,
                       fixture_repo=repo if args.fixture else None, attached=False)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    workspace = parser.add_mutually_exclusive_group(required=True)
    workspace.add_argument("--repo", type=Path, help="local checkout; snapshot uses committed blobs, not working files")
    workspace.add_argument("--profile", type=Path, help="operator-owned Gate B multi-source profile JSON")
    workspace.add_argument("--fixture", action="store_true")
    workspace.add_argument("--attach-staged", type=Path, help="staged.json from --stage-iso to attach to an already-booted VM")
    provenance = parser.add_mutually_exclusive_group()
    provenance.add_argument("--upstream", help="local refs/remotes/... ref; no fetch is performed")
    provenance.add_argument("--allow-unpublished", action="store_true")
    parser.add_argument("--revision", help="HEAD (default) or a full commit ID; for --repo only")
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
    parser.add_argument("--use-broker", action="store_true", help="start and destroy through the installed SYSTEM broker")
    parser.add_argument("--worker-vhdx", type=Path, default=_DEFAULT_WORKER)
    parser.add_argument("--worker-sha256", help="trusted worker-image digest; required when starting a real workspace VM")
    parser.add_argument("--work-root", type=Path, default=Path(r"D:\NightShift\gate-c-runs"))
    parser.add_argument("--review-dir", type=Path)
    parser.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS)
    parser.add_argument("--max-tool-calls", type=int, default=DEFAULT_MAX_TOOL_CALLS)
    parser.add_argument("--deadline-seconds", type=float, default=DEFAULT_DEADLINE_SECONDS)
    parser.add_argument("--compact-trigger-kb", type=int, default=DEFAULT_COMPACT_TRIGGER_BYTES // 1024,
                        help="trigger in KiB of estimated history; 0 disables compaction")
    parser.add_argument("--keep-recent-steps", type=int, default=DEFAULT_KEEP_RECENT_STEPS)
    parser.add_argument("--memory-mb", type=int, default=4096)
    parser.add_argument("--cpus", type=int, default=2)
    parser.add_argument("--print-patch", action="store_true", help="include patch paths in the JSON report")
    args = parser.parse_args(argv)
    for option, value in (("--approve-preview", args.approve_preview), ("--worker-sha256", args.worker_sha256)):
        if value is not None and not _SHA.fullmatch(value):
            parser.error(f"{option} must be 64 lowercase hexadecimal digits")
    if args.profile is not None and (args.upstream is not None or args.allow_unpublished
                                     or args.revision is not None or args.exclude):
        parser.error("--upstream, --allow-unpublished, --revision and --exclude are for --repo; edit the profile instead")
    if args.use_broker:
        if args.attach_staged or args.stage_iso or args.preview_only:
            parser.error("--use-broker starts and destroys a VM and cannot be combined with stage/attach/preview")
        if args.worker_vhdx != _DEFAULT_WORKER or args.worker_sha256 not in (None, WORKER_IMAGE_SHA256):
            parser.error("--use-broker uses only the installed, pinned worker image")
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
    if args.fixture and (args.upstream or args.approve_preview or args.revision is not None or args.exclude):
        parser.error("fixture generates its own committed snapshot without provenance, exclusions or approval flags")
    if args.repo and not (args.upstream or args.allow_unpublished):
        parser.error("--repo requires --upstream or explicit --allow-unpublished")
    real_workspace = args.repo is not None or args.profile is not None
    if args.stage_iso:
        if real_workspace and not args.approve_preview:
            parser.error("--stage-iso for --repo or --profile requires --approve-preview")
    elif not args.preview_only:
        if not args.provider:
            parser.error("a live run requires --provider")
        if real_workspace and not (args.approve_preview and (args.use_broker or args.worker_sha256)
                                   and (args.task or args.task_file)):
            parser.error("a real run requires --approve-preview, --task or --task-file, "
                         "and either --worker-sha256 or --use-broker")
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
