"""Read bounded excerpts from a Sandbox review bundle without following links."""

from __future__ import annotations

import hmac
import json
from typing import Any

from night_shifts.gate_b_files import open_directory
from night_shifts.gate_b_profile import PreviewError, parse_profile, portable
from night_shifts.sandbox_policy import MAX_INSPECT_PATCH_BYTES, inspect_review_changes
from night_shifts.sandbox_queue import SandboxJob
from night_shifts.sandbox_watcher import read_quarantine_summary

_MAX_SUMMARY_BYTES = 2 * 1024 * 1024
_MAX_PATCH_BYTES = 32 * 1024
_MAX_PATH_LIST_BYTES = 16 * 1024
_MAX_FINAL_BYTES = 32 * 1024
_MAX_VERIFY_BYTES = 16 * 1024


def _bounded_paths(paths: object, remaining: int) -> tuple[list[str], int, bool]:
    if not isinstance(paths, list):
        raise ValueError('Invalid exported file list')  # noqa: TRY004 - invalid serialized input
    excerpt: list[str] = []
    for value in paths:
        if not isinstance(value, str) or any(part.casefold() == '.git' for part in value.split('/')):
            raise ValueError('Invalid exported file path')
        name = portable(tuple(value.split('/')))
        cost = len(json.dumps(name)) + 2
        if cost > remaining:
            return excerpt, remaining, True
        excerpt.append(name)
        remaining -= cost
    return excerpt, remaining, False


def _verification_receipt(job: SandboxJob, session: object) -> dict[str, Any]:
    limits = job.request.limits
    receipt = session.get('verification') if isinstance(session, dict) else None
    if not isinstance(receipt, dict):
        return {'command': limits.verify_command, 'source': limits.verify_source, 'status': 'not_run'}
    output = receipt.get('output_tail')
    encoded = output.encode('utf-8', errors='replace') if isinstance(output, str) else b''
    exit_code = receipt.get('exit_code')
    source = limits.verify_source or receipt.get('source')
    timed_out = receipt.get('timed_out') is True
    ok = receipt.get('ok') is True and not timed_out and type(exit_code) is int and exit_code == 0
    return {
        'command': limits.verify_command, 'source': source[:63] if isinstance(source, str) else '',
        'status': 'timeout' if timed_out else 'pass' if ok else 'fail',
        'exit_code': exit_code if type(exit_code) is int else None,
        'ok': ok, 'timed_out': timed_out,
        'output_tail': encoded[-_MAX_VERIFY_BYTES:].decode('utf-8', errors='ignore'),
        'output_truncated': len(encoded) > _MAX_VERIFY_BYTES,
    }


def read_review(job: SandboxJob, *, max_patch_chars: int) -> dict[str, Any]:
    if type(max_patch_chars) is not int or not 1000 <= max_patch_chars <= 64_000:
        raise ValueError('max_patch_chars must be an integer from 1000 to 64000')
    if job.status not in ('completed', 'cancelled', 'failed', 'paused'):
        return {'review_available': False, 'note': 'Wait for the job to finish before reading its review bundle.'}
    review_dir = job.request.review_dir  # Enter through the no-follow reader before touching any child.
    profile = parse_profile(job.request.profile_json.encode('ascii'))
    expected = {source.name: source.kind for source in profile.sources if source.access == 'writable'}
    patch_budget, paths_budget = max_patch_chars, _MAX_PATH_LIST_BYTES
    inspection_budget = MAX_INSPECT_PATCH_BYTES
    with open_directory(review_dir) as directory:
        with directory.file('summary.json') as stream:
            raw = stream.read(_MAX_SUMMARY_BYTES + 1)
        if len(raw) > _MAX_SUMMARY_BYTES:
            raise ValueError('Review summary exceeds the display limit; inspect the bundle manually')
        summary = json.loads(raw.decode('utf-8'))
        if (not isinstance(summary, dict) or summary.get('job_id') != job.job_id
                or not isinstance(summary.get('preview_sha256'), str)
                or not hmac.compare_digest(summary['preview_sha256'], job.request.preview_sha256)):
            raise ValueError('Review summary does not match the approved job')
        records = summary.get('sources')
        if not isinstance(records, list) or len(records) != len(expected):
            raise ValueError('Review summary does not match the approved writable sources')
        sources = []
        inspected_sources: list[dict[str, Any]] = []
        keys: tuple[str, ...]
        for item in records:
            if not isinstance(item, dict) or not isinstance(item.get('source'), str):
                raise ValueError('Invalid exported source')  # noqa: TRY004 - invalid serialized input
            name, kind = item['source'], item.get('kind')
            if name not in expected or kind != expected.pop(name):
                raise ValueError('Review summary does not match the approved writable sources')
            excerpt: dict[str, Any] = {'source': name, 'kind': kind}
            inspected: dict[str, Any] = {'source': name}
            if kind == 'git':
                patch = f'sources/{name}/changes.patch'
                if item.get('patch_file') != patch:
                    raise ValueError('Unexpected patch path')
                with (directory.child('sources') as files, files.child(name) as source_dir,
                      source_dir.file('changes.patch') as stream):
                    limit = min(patch_budget, _MAX_PATCH_BYTES)
                    data = stream.read(max(inspection_budget, limit) + 1)
                inspected.update(patch=data[:inspection_budget].decode('utf-8', errors='replace'),
                                 patch_truncated=len(data) > inspection_budget)
                inspection_budget -= min(len(data), inspection_budget)
                excerpt.update(patch_file=patch, patch_excerpt=data[:limit].decode('utf-8', errors='replace'),
                               patch_truncated=len(data) > limit)
                patch_budget -= min(len(data), limit)
                keys = ('untracked_files',)
            else:
                keys = ('changed_files', 'deleted_files')
            for key in keys:
                names, paths_budget, truncated = _bounded_paths(item.get(key), paths_budget)
                excerpt[key] = names
                inspected[key] = item[key]
                if truncated:
                    excerpt[key + '_truncated'] = True
            sources.append(excerpt)
            inspected_sources.append(inspected)
    session = summary.get('session_output')
    final = session.get('final_response') if isinstance(session, dict) else None
    if isinstance(final, str):
        encoded = final.encode('utf-8', errors='replace')
        final = encoded[:_MAX_FINAL_BYTES].decode('utf-8', errors='replace')
        final_truncated = len(encoded) > _MAX_FINAL_BYTES
    else:
        final, final_truncated = None, False
    result: dict[str, Any] = {
        'review_available': True, 'final_response': final, 'final_response_truncated': final_truncated,
        'sources': sources,
        'policy_findings': inspect_review_changes({'sources': inspected_sources}, job.request.policy),
    }
    if job.request.limits.verify_command:
        result['verification'] = _verification_receipt(job, session)
    quarantine = read_quarantine_summary(job.request.review_dir)
    if quarantine is not None:
        result['safety_quarantine'] = quarantine
    return result


def safe_review(job: SandboxJob, *, max_patch_chars: int) -> dict[str, Any]:
    try:
        return read_review(job, max_patch_chars=max_patch_chars)
    except (OSError, PreviewError, ValueError, RecursionError):
        return {'review_available': False,
                'note': 'Review bundle is missing, unsafe, invalid, unreadable, or exceeds display limits.'}
