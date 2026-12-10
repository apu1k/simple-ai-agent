"""Review path and patch inspection uses its own bounded, no-follow reads."""

import hashlib
import json
from pathlib import Path

import pytest

from night_shifts.gate_b_runner import write_review_bundle
from night_shifts.sandbox_policy import SandboxPolicy
from night_shifts.sandbox_queue import ApprovedSandboxJob, SandboxQueue
from night_shifts.sandbox_review import read_review, safe_review


def test_review_policy_checks_beyond_display_excerpt_and_lists(tmp_path: Path) -> None:
    queue = SandboxQueue(tmp_path / 'queue.sqlite3')
    profile = {'version': 1, 'sources': [
        {'name': 'code', 'kind': 'git', 'path': str(tmp_path / 'repo'), 'access': 'writable', 'allow_unpublished': True},
    ]}
    review_dir = tmp_path / 'review'
    digest = 'a' * 64
    job = queue.enqueue(ApprovedSandboxJob(
        json.dumps(profile), digest, 'fixture', 'fixture', 'Review the fixture.', tmp_path / 'work', review_dir,
        policy=SandboxPolicy(('src/**',)),
    ))
    queue.claim_next_job('runner')
    job = queue.complete_job(job.job_id, 'runner', status='failed', cleanup_status='cleaned', session_status='budget_exceeded')
    patch = ('diff --git a/src/ok.txt b/src/ok.txt\n--- a/src/ok.txt\n+++ b/src/ok.txt\n@@ -0,0 +1 @@\n+'
             + 'x' * 2000 + '\ndiff --git a/elsewhere.txt b/elsewhere.txt\nnew file mode 100755\n')
    write_review_bundle(review_dir, job_id=job.job_id, preview_sha256=digest, manifest_sha256='b' * 64,
                        guest_hello={}, exported={'total_exported_bytes': len(patch), 'sources': [{
                            'source': 'code', 'kind': 'git', 'patch': patch,
                            'patch_sha256': hashlib.sha256(patch.encode()).hexdigest(),
                            'untracked_files': [{'path': 'new.txt', 'size': 0, 'content_b64': '',
                                                 'sha256': hashlib.sha256(b'').hexdigest()}],
                        }]}, session_output={'final_response': 'Budget reached.'})
    review = read_review(job, max_patch_chars=1000)
    assert review['review_available'] and review['final_response'] == 'Budget reached.'
    [source] = review['sources']
    assert source['patch_truncated'] and 'elsewhere' not in source['patch_excerpt']
    assert source['untracked_files'] == ['new.txt']
    assert {(finding['code'], finding['path']) for finding in review['policy_findings']['findings']} == {
        ('out_of_scope_write', 'elsewhere.txt'), ('executable_mode', 'elsewhere.txt'), ('out_of_scope_write', 'new.txt'),
    }
    path = review_dir / source['patch_file']
    target = tmp_path / 'not-a-patch'
    path.rename(target)
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip('Cannot create symlinks on this host')
    assert not safe_review(job, max_patch_chars=1000)['review_available']
