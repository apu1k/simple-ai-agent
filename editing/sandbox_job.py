"""Prepare a human-reviewable Sandbox proposal and enqueue it only after approval."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import sys
import unicodedata
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from editing.model import (
    EditStatus,
    SandboxJobPlan,
    resolve_sandbox_verify_source,
    validate_sandbox_verification,
)
from night_shifts.gate_b_files import open_directory
from night_shifts.gate_b_git import open_git
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import (
    PreviewError,
    Profile,
    Source,
    parse_profile,
    requires_snapshot,
)
from night_shifts.gate_b_stage import stage_preview
from night_shifts.gate_c_live import _reject_elevated_host
from night_shifts.sandbox_broker_client import SandboxBrokerClient
from night_shifts.sandbox_broker_protocol import SandboxBrokerError
from night_shifts.sandbox_excludes import (
    DEFAULT_EXCLUDES,
    _DefaultExcludes,
    resolve_repo_excludes,
)
from night_shifts.sandbox_queue import (
    ApprovedSandboxJob,
    SandboxJob,
    SandboxLimits,
    SandboxQueue,
    SandboxQueueError,
)
from night_shifts.sandbox_runner import (
    _verified_preview,
    default_queue_db_path,
    spawn_supervisor,
)


def default_runs_root() -> Path:
    value = os.environ.get('AI_AGENT_SANDBOX_RUNS_ROOT') or r'D:\NightShift\sandbox_runs'
    return Path(value).expanduser().resolve()


def broker_installed() -> bool:
    try:
        return SandboxBrokerClient().is_installed()
    except (OSError, ValueError, SandboxBrokerError):
        return False


def _check_paths(profile: Profile, db_path: Path, runs_root: Path) -> None:
    for output in (db_path, runs_root):
        if not output.is_absolute() or len(output.parts) <= 1 or output != output.resolve():
            raise ValueError('Sandbox queue and runs paths must be canonical, absolute local paths')
        if os.name == 'nt' and not re.fullmatch(r'[a-zA-Z]:', output.drive):
            raise ValueError('Sandbox queue and runs paths must be on local drives')
        for source in profile.sources:
            root = source.path.resolve(strict=True)
            if output.is_relative_to(root) or root.is_relative_to(output):
                raise ValueError('Sandbox queue and runs paths must not overlap any workspace source')


def build_profile_for_tool(
    cwd: Path, *, repo_path: str = '', profile_path: str = '', revision: str | None = None,
    upstream: str | None = None, allow_unpublished: bool | None = None, exclude: list[str] | None = None,
    access: str | None = None, include_default_excludes: bool | _DefaultExcludes = DEFAULT_EXCLUDES,
    input_mode: str | None = None,
) -> tuple[Path, Profile]:
    if (not isinstance(repo_path, str) or not isinstance(profile_path, str)
            or bool(repo_path.strip()) == bool(profile_path.strip())):
        raise ValueError('Provide exactly one of repo_path or profile_path')
    # Keep source paths lexical so Gate B can reject links rather than silently follow them.
    selected_path = profile_path if profile_path.strip() else repo_path
    location = Path(os.path.abspath(cwd / Path(selected_path).expanduser()))
    if profile_path.strip():
        if (include_default_excludes is not DEFAULT_EXCLUDES
                or any(value is not None for value in (revision, upstream, allow_unpublished, exclude, access, input_mode))):
            raise ValueError('Revision, upstream, allow_unpublished, exclude, access, input_mode and '
                             'include_default_excludes are for repo_path only')
        with open_directory(location.parent) as directory, directory.file(location.name) as stream:
            profile = parse_profile(stream.read(256 * 1024 + 1))
    else:
        enabled = True if include_default_excludes is DEFAULT_EXCLUDES else include_default_excludes
        if not isinstance(enabled, bool):
            raise ValueError('include_default_excludes must be a boolean')
        if input_mode not in (None, 'published', 'committed', 'working_tree'):
            raise ValueError('input_mode must be published, committed or working_tree')
        rules = ([] if exclude is None else exclude) if input_mode == 'working_tree' else resolve_repo_excludes(
            location, exclude=exclude, include_default_excludes=enabled,
        )
        allow = (upstream is None if input_mode is None else input_mode != 'published')
        profile = parse_profile(canonical({'version': 1, 'sources': [{
            'name': 'code', 'kind': 'git', 'path': str(location),
            'access': 'writable' if access is None else access,
            'revision': 'HEAD' if revision is None else revision, 'upstream': upstream,
            'allow_unpublished': allow if allow_unpublished is None else allow_unpublished,
            **({'input_mode': input_mode} if input_mode is not None else {}),
            **({'include_default_excludes': enabled} if input_mode == 'working_tree' else {}),
            'exclude': rules,
        }]}))
    _check_paths(profile, default_queue_db_path(), default_runs_root())
    return location, profile


def _profile_json(profile: Profile) -> str:
    sources = []
    for source in profile.sources:
        item = asdict(source)
        item['path'] = str(source.path)
        if source.kind != 'git':
            for key in ('revision', 'upstream', 'allow_unpublished'):
                item.pop(key)
        if source.input_mode is None:
            item.pop('input_mode')
        if source.input_mode != 'working_tree':
            item.pop('include_default_excludes')
        sources.append(item)
    raw = canonical({'version': 1, 'max_bytes': profile.max_bytes, 'sources': sources})
    parse_profile(raw)  # Enforce size and schema on the persisted form too.
    return raw.decode('ascii')


def pin_git_revisions(profile: Profile) -> Profile:
    """Resolve symbolic 'HEAD' Git sources to their immutable 40-char commit OID."""
    changed = False
    pinned: list[Source] = []
    for source in profile.sources:
        if source.kind == 'git' and source.revision == 'HEAD' and source.input_mode != 'working_tree':
            with open_git(source) as git:
                pinned.append(replace(source, revision=git.revision))
            changed = True
        else:
            pinned.append(source)
    return replace(profile, sources=tuple(pinned)) if changed else profile


def compute_preview(profile: Profile) -> dict[str, Any]:
    profile = pin_git_revisions(profile)
    preview = build_preview(profile)
    sources = preview['sources']
    assert isinstance(sources, list)
    fields = ('name', 'kind', 'access', 'path', 'revision', 'files', 'bytes', 'sensitive_name_warnings')
    summary = {key: preview[key] for key in ('preview_sha256', 'total_files', 'total_bytes')}
    summary['sources'] = []
    for spec, raw in zip(profile.sources, sources, strict=True):
        source = {key: raw[key] for key in fields}
        if spec.kind == 'git':
            branch = raw.get('branch')
            if spec.input_mode is None:
                # Keep legacy approvals/digests insensitive to branch renames.
                with open_git(spec, report_branch=True) as git:
                    branch = git.branch
            source.update(input_mode=spec.git_mode, branch=branch, base_commit=raw['revision'])
        if spec.input_mode == 'working_tree':
            source.update(dirty_counts=raw['dirty_counts'], effective_exclude=raw['effective_exclude'])
        summary['sources'].append(source)
    if len(canonical(summary)) > 64 * 1024:
        raise ValueError('Sandbox preview has too many warnings to review; narrow the workspace or exclude sensitive files')
    return summary


def _target(provider: str, model: str) -> str:
    from llm.providers import PROVIDERS

    if not isinstance(provider, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', provider):
        raise ValueError('An explicit configured provider key is required')
    config = PROVIDERS.get(provider)
    if config is None or config.api_type == 'completions':
        raise ValueError('Select a configured provider with native tool support')
    model = model or config.default_model
    if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:@-]{0,199}', model):
        raise ValueError('An explicit valid model ID is required')
    return model


def configured_credentials() -> tuple[str, ...]:
    from llm.providers import PROVIDERS

    return tuple(sorted({config.api_key for config in PROVIDERS.values() if config.api_key and len(config.api_key) >= 8},
                        key=len, reverse=True))


def _check_review_text(*texts: str) -> None:
    # Catch known credentials accidentally pasted into proposal fields. This is not a general-purpose secret scanner.
    if any(secret in text for secret in configured_credentials() for text in texts):
        raise ValueError('Sandbox proposal contains a configured credential; remove it before proposing a job')


def _check_task(task_prompt: str) -> None:
    if not isinstance(task_prompt, str) or not task_prompt.strip() or len(task_prompt.encode('utf-8')) > 32 * 1024:
        raise ValueError('task_prompt must be nonempty UTF-8 and at most 32 KiB')
    if any(ch not in '\t\n\r' and unicodedata.category(ch) in ('Cc', 'Cf') for ch in task_prompt):
        raise ValueError('task_prompt may not contain hidden controls')


def prepare_sandbox_job(
    display_path: Path, profile: Profile, *, provider: str, model: str, task_prompt: str,
    limits: SandboxLimits | None = None, depends_on_job_id: str | None = None, allow_sensitive_names: bool = False,
    model_settings: dict[str, Any] | None = None,
    allowed_write_globs: list[str] | None = None, denied_write_globs: list[str] | None = None,
    max_steps: int | None = None, max_tool_calls: int | None = None, deadline_seconds: float | None = None,
    keep_recent_steps: int | None = None, compact_every_steps: int | None = None, max_cost_usd: float | None = None,
    max_stalled_epochs: int | None = None, allow_overlap: bool | None = None,
    verify_command: str = '', verify_source: str = '',
) -> tuple[Path, SandboxJobPlan, str]:
    overrides = {'max_steps': max_steps, 'max_tool_calls': max_tool_calls, 'deadline_seconds': deadline_seconds,
                     'keep_recent_steps': keep_recent_steps, 'compact_every_steps': compact_every_steps,
                     'max_cost_usd': max_cost_usd, 'max_stalled_epochs': max_stalled_epochs, 'allow_overlap': allow_overlap}
    limits = replace(limits or SandboxLimits(), **{key: value for key, value in overrides.items() if value is not None})
    command, source = validate_sandbox_verification(verify_command, verify_source)
    limits = replace(limits, verify_command=command or limits.verify_command, verify_source=source or limits.verify_source)
    if limits.verify_command or limits.verify_source:
        limits = replace(limits, verify_source=resolve_sandbox_verify_source(
            limits.verify_source, [source.name for source in profile.sources if source.access == 'writable'],
        ))
    limits = limits.with_default_run_budget()
    model = _target(provider, model)
    _check_task(task_prompt)
    if type(allow_sensitive_names) is not bool:
        raise ValueError('allow_sensitive_names must be a boolean')
    db_path, runs_root = default_queue_db_path(), default_runs_root()
    _check_paths(profile, db_path, runs_root)
    if depends_on_job_id is not None:
        if not isinstance(depends_on_job_id, str) or not re.fullmatch(r'sbx-[0-9a-f]{32}', depends_on_job_id):
            raise ValueError('Invalid prerequisite job ID')
        dependency = SandboxQueue(db_path, read_only=True).get(depends_on_job_id) if db_path.is_file() else None
        if dependency is None or dependency.status in ('failed', 'cancelled'):
            raise ValueError('Prerequisite Sandbox job does not exist or did not complete')
    profile = pin_git_revisions(profile)
    summary = compute_preview(profile)
    if limits.verify_command:
        summary['verify_command'] = limits.verify_command
        summary['verify_source'] = limits.verify_source
    warnings = any(source['sensitive_name_warnings'] for source in summary['sources'])
    if warnings and not allow_sensitive_names:
        raise ValueError('Credential-like filenames detected; exclude them or explicitly request review of the override')
    job_id = f'sbx-{uuid4().hex}'
    plan = SandboxJobPlan(
        job_id=job_id, profile_json=_profile_json(profile), preview_sha256=summary['preview_sha256'],
        preview_summary_json=canonical(summary).decode('ascii'), provider=provider, model=model, task_prompt=task_prompt,
        depends_on_job_id=depends_on_job_id, queue_db_path=str(db_path), runs_root=str(runs_root),
        allow_sensitive_names=allow_sensitive_names, model_settings={} if model_settings is None else model_settings,
        allowed_write_globs=allowed_write_globs, denied_write_globs=denied_write_globs,
        **asdict(limits),
    )
    active_settings = ', '.join(f'{key}={value}' for key, value in plan.model_settings.items()
                                if value is not None and value is not False)
    broker = 'detected' if broker_installed() else 'not detected (job can queue but will not auto-start)'
    lines = [f'Pending Sandbox job: {job_id}', f'Provider/model: {provider} / {model}',
             f'Model settings: {active_settings or "defaults"}',
             'The provider may receive the task and snippets from these sources.',
             f'Preview SHA-256: {plan.preview_sha256}', f'Queue DB: {db_path}', f'Runs root: {runs_root}',
             f'Local Sandbox broker: {broker}', f'Prerequisite: {depends_on_job_id or "none"}',
             'Limits: ' + ', '.join(f'{key}={value}' for key, value in asdict(limits).items()
                                    if key not in ('verify_command', 'verify_source'))]
    if plan.verify_command:
        lines.append(f'Fixed guest verification ({plan.verify_source}): {plan.verify_command}')
    policy = plan.policy
    lines.extend((
        'Allowed write globs: ' + (', '.join(map(ascii, policy.allowed_write_globs)) or 'unrestricted'),
        'Denied write globs: ' + (', '.join(map(ascii, policy.denied_write_globs)) or 'none'),
        'Write scope applies to file-edit tools. Review also flags out-of-scope exported changes.',
    ))
    if warnings:
        lines.append('WARNING: Credential-like filenames are included under the requested override. Verify every warning.')
    for source, spec in zip(summary['sources'], profile.sources, strict=True):
        rules = source.get('effective_exclude', spec.exclude)
        exclusions = ', '.join(ascii(rule) for rule in rules)
        if len(exclusions) > 512:
            exclusions = exclusions[:512] + '… (truncated)'
        lines.append(f"- {source['name']}: {source['kind']} ({source['access']}), "
                     f"{source['files']} files / {source['bytes']} bytes")
        lines.append(f"  Path: {source['path']}")
        lines.append(f"  Exclusions ({len(rules)} rules, in order): {exclusions or 'none'}")
        if source['revision'] is not None:
            branch = ascii(source['branch']) if source['branch'] is not None else '(detached HEAD)'
            lines.append(f"  Branch: {branch} · Base commit: {source['base_commit']} · Snapshot mode: {source['input_mode']}")
        if source.get('input_mode') == 'working_tree':
            counts = source['dirty_counts']
            lines.append(f"  Selected snapshot vs HEAD: Modified {counts['modified']} / Added {counts['added']} / "
                         f"Deleted {counts['deleted']}")
        for name in source['sensitive_name_warnings']:
            lines.append(f'  WARNING: {name!r}')
    lines.extend(('', 'Exact task to send (do not include secrets):', '---', task_prompt))
    review = '\n'.join(lines)
    _check_review_text(review, str(display_path), plan.profile_json, plan.preview_summary_json)
    return display_path, plan, review


def ensure_background_runner(db_path: Path) -> str:
    if os.environ.get('AI_AGENT_SANDBOX_AUTO_START_RUNNER', '1') != '1':
        return 'runner auto-start disabled'
    if sys.platform != 'win32' or not broker_installed():
        return 'runner not auto-started (Windows Sandbox broker not detected)'
    try:
        # Never start a model or SYSTEM task here. The existing supervisor lock is
        # authoritative; a candidate started while another is active exits harmlessly.
        max_concurrent = max(1, min(8, int(os.environ.get('AI_AGENT_SANDBOX_MAX_CONCURRENT', '4'))))
        max_memory_mb = max(1024, min(32768, int(os.environ.get('AI_AGENT_SANDBOX_MAX_TOTAL_MEMORY_MB', '12288'))))
        max_cpus = max(1, min(16, int(os.environ.get('AI_AGENT_SANDBOX_MAX_TOTAL_CPUS', '8'))))
        spawn_supervisor(db_path, max_concurrent=max_concurrent, max_total_memory_mb=max_memory_mb,
                         max_total_cpus=max_cpus, exit_on_cleanup_hold=True)
    except OSError:
        return 'runner launch failed (job remains queued; start the supervisor manually)'
    return 'runner launch requested; check Sandbox status for progress'


def submit_sandbox_steering(queue: SandboxQueue, job_id: str, message: str) -> dict[str, Any]:
    if isinstance(message, str) and any(secret in message for secret in configured_credentials()):
        raise ValueError('Steering note contains a configured credential.')
    return queue.add_steering_note(job_id, message)


def resume_approved_sandbox_job(queue: SandboxQueue, job_id: str, *, extra_steps: int = 0,
                                extra_deadline_seconds: float = 0.0,
                                max_cost_usd: float | None = None, extra_tool_calls: int = 0) -> tuple[SandboxJob, str]:
    job = queue.resume_job(job_id, extra_steps=extra_steps, extra_deadline_seconds=extra_deadline_seconds,
                           max_cost_usd=max_cost_usd, extra_tool_calls=extra_tool_calls)
    try:
        runner = ensure_background_runner(queue.path)
    except Exception:  # noqa: BLE001 - the queue write already committed
        runner = 'runner launch not confirmed; the job is queued'
    return job, runner


def apply_sandbox_job(plan: SandboxJobPlan) -> tuple[EditStatus, str]:
    try:
        _reject_elevated_host()
        _target(plan.provider, plan.model)
        _check_task(plan.task_prompt)
        _check_review_text(plan.task_prompt, plan.verify_command)
        profile = parse_profile(plan.profile_json.encode('ascii'))
        db_path, runs_root = Path(plan.queue_db_path), Path(plan.runs_root)
        _check_paths(profile, db_path, runs_root)
        if not re.fullmatch(r'sbx-[0-9a-f]{32}', plan.job_id):
            raise ValueError('invalid approved job ID')
        preview = _verified_preview(profile, plan.preview_sha256, allow_sensitive_names=plan.allow_sensitive_names)
        job_root = runs_root / plan.job_id
        if os.path.lexists(job_root):
            raise ValueError('Job output directory already exists')
        limits = SandboxLimits(
            max_steps=plan.max_steps, max_tool_calls=plan.max_tool_calls, deadline_seconds=plan.deadline_seconds,
            compact_trigger_bytes=plan.compact_trigger_bytes, keep_recent_steps=plan.keep_recent_steps,
            memory_mb=plan.memory_mb, cpus=plan.cpus, compact_every_steps=plan.compact_every_steps,
            max_cost_usd=plan.max_cost_usd, max_stalled_epochs=plan.max_stalled_epochs, allow_overlap=plan.allow_overlap,
            verify_command=plan.verify_command, verify_source=plan.verify_source,
        )
        if limits.verify_command or limits.verify_source:
            resolve_sandbox_verify_source(limits.verify_source, [s.name for s in profile.sources if s.access == 'writable'])
        queue = SandboxQueue(db_path)
        manifest_sha = None
        created_run = False
        try:
            if requires_snapshot(profile):
                runs_root.mkdir(parents=True, exist_ok=True)
                with open_directory(runs_root, allow_dir_writes=True):
                    job_root.mkdir(mode=0o700, exist_ok=False)
                created_run = True
                seal = stage_preview(profile, preview, plan.preview_sha256, job_root / 'snapshot')
                manifest_sha = seal['manifest_sha256']
            job = queue.enqueue(ApprovedSandboxJob(
                profile_json=plan.profile_json, preview_sha256=plan.preview_sha256, provider=plan.provider,
                model=plan.model, task_prompt=plan.task_prompt, work_root=job_root / 'work', review_dir=job_root / 'review',
                limits=limits, preview_summary_json=plan.preview_summary_json, depends_on_job_id=plan.depends_on_job_id,
                allow_sensitive_names=plan.allow_sensitive_names, model_settings=plan.model_settings, policy=plan.policy,
                snapshot_manifest_sha256=manifest_sha,
            ), job_id=plan.job_id)
        except (OSError, ValueError, RuntimeError):
            # SQLite errors are intentionally not caught here: do not remove a
            # snapshot if the queue transaction's outcome is unknown.
            if created_run:
                shutil.rmtree(job_root, ignore_errors=True)
            raise
    except SandboxQueueError as exc:
        return 'rejected', f'Sandbox job was not queued: {exc}.'
    except (PreviewError, OSError, ValueError, RuntimeError):
        return 'rejected', 'Sandbox job was not queued: the approved workspace or settings could not be verified.'
    except sqlite3.Error:
        return 'outcome_unknown', f'Queue outcome unknown for {plan.job_id}. Inspect sandbox_status before retrying.'
    try:
        runner = ensure_background_runner(Path(plan.queue_db_path))
    except Exception:  # noqa: BLE001 - the queue write already committed
        runner = 'runner launch not confirmed; the job is queued'
    return 'applied', f'Queued Sandbox job {job.job_id} ({plan.provider}/{plan.model}). {runner}.'
