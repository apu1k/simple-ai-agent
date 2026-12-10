"""Deterministic policy validation, overlap, and bounded diff inspection."""

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from night_shifts.gate_b_profile import Source
from night_shifts.sandbox_policy import (
    MAX_INSPECT_PATCH_BYTES,
    SandboxPolicy,
    inspect_review_changes,
    policies_may_overlap,
    validate_sandbox_policy,
    write_scope_violation,
)


@pytest.mark.parametrize('glob', ['../src/**', '/src/**', './src/**', '.GiT/**', 'x/.git/config', 'x//y', '',
                                  'src\\a', 'x\x00y', 'x\x1fy', 'x\u202ey', 'C:/repo/a', 'x/a**z', 'x/[abc', '!src/**'])
def test_reject_invalid_globs(glob: str) -> None:
    with pytest.raises(ValueError):
        validate_sandbox_policy({'allowed_write_globs': [glob]})
    with pytest.raises(ValueError):
        SandboxPolicy(denied_write_globs=(glob,))


@pytest.mark.parametrize('payload', [{'max_repeated_failures': True}, {'max_same_file_edits': 0},
                                     {'max_total_tokens': -1}, {'max_total_tokens': 10**12},
                                     {'denied_write_globs': 'src/**'}, {'unknown': True}, []])
def test_reject_invalid_policy_objects(payload: object) -> None:
    with pytest.raises(ValueError):
        validate_sandbox_policy(payload)


def test_glob_star_deny_precedence_and_json_roundtrip() -> None:
    policy = SandboxPolicy(('src/**/test_[ab].py', 'docs/*.md'), ('**/private/**',), max_total_tokens=1000)
    assert validate_sandbox_policy(json.loads(json.dumps(asdict(policy)))) == policy
    assert write_scope_violation(policy, 'src/test_a.py') is None
    assert write_scope_violation(policy, 'src/one/two/test_b.py') is None
    assert write_scope_violation(policy, 'src/private/test_b.py') == 'path matched denied_write_globs'
    assert write_scope_violation(policy, 'docs/nested/page.md') == 'path is outside allowed_write_globs'
    assert write_scope_violation(policy, 'src/.git/HEAD') == 'invalid portable write path'


def test_conservative_overlap_of_writable_roots(tmp_path: Path) -> None:
    repo = tmp_path / 'repo'
    root = Source('a', 'git', repo, 'writable')
    same = Source('other_name', 'folder', repo, 'writable')
    nested = Source('nest', 'folder', repo / 'tools', 'writable')
    other = Source('other', 'git', tmp_path / 'repo-other', 'writable')
    reader = Source('reader', 'git', repo, 'read-only')
    core = SandboxPolicy(('core/**',))
    tools = SandboxPolicy(('tools/**',))
    assert not policies_may_overlap(core, [root], tools, [same])
    assert not policies_may_overlap(core, [root], core, [other])
    assert not policies_may_overlap(SandboxPolicy(), [root], SandboxPolicy(), [reader])
    assert policies_may_overlap(core, [root], tools, [nested])
    assert policies_may_overlap(core, [root], SandboxPolicy(), [same])
    assert policies_may_overlap(core, [root], SandboxPolicy(('Core/a.py',)), [same])
    assert policies_may_overlap(core, [root], SandboxPolicy(('**/*.py',), ('core/**',)), [same])


def test_inspection_detects_scope_test_weakening_and_runtime_primitives() -> None:
    patch = '''diff --git a/tests/test_f.py b/tests/test_f.py
--- a/tests/test_f.py
+++ b/tests/test_f.py
@@ -1,7 +1,5 @@
 import pytest
\x20
+@pytest.mark.xfail(reason="fixture")
 def test_example():
-    assert thing()
-
-def test_other():
-    assert other()
+    pytest.skip("fixture")
diff --git a/src/main.py b/src/main.py
--- a/src/main.py
+++ b/src/main.py
@@ -1,2 +1,4 @@
 def check(value):
-    return value
+    import os as operating_system
+    operating_system.system(value)
+    return eval(value)
'''
    policy = SandboxPolicy(('src/**', 'tests/**', 'docs/**'), ('**/private/**',))
    result = inspect_review_changes({'patch': patch, 'untracked_files': ['docs/private/data', 'docs/ok.md'],
                                     'changed_files': ['out.md'], 'deleted_files': ['out.md']}, policy)
    codes = {(f['code'], f['path'], f['severity']) for f in result['findings']}
    assert codes == {
        ('out_of_scope_write', 'docs/private/data', 'high'), ('out_of_scope_write', 'out.md', 'high'),
        ('test_skip_added', 'tests/test_f.py', 'medium'), ('test_function_removed', 'tests/test_f.py', 'medium'),
        ('test_assert_removed', 'tests/test_f.py', 'medium'), ('risky_runtime_primitive', 'src/main.py', 'medium'),
    }
    assert result['warning_count'] == len(codes) and not result['ok']


def test_structural_checks_ignore_context_strings_comments_and_replaced_assertions() -> None:
    patch = '''diff --git a/src/file.py b/src/file.py
--- a/src/file.py
+++ b/src/file.py
@@ -1,2 +1,4 @@
 print("normal")
 eval(existing)
+# exec("not a call") and subprocess.run("no")
+message = "eval(value) and GIT binary patch"
diff --git a/test_example.py b/test_example.py
--- a/test_example.py
+++ b/test_example.py
@@ -8 +8,3 @@
-    assert previous()
+    assert replacement()
+    # pytest.skip("no")
+    msg = "@pytest.mark.xfail"
'''
    assert inspect_review_changes({'patch': patch}) == {'ok': True, 'warning_count': 0, 'findings': []}


def test_git_quoted_rename_binary_symlink_and_executable_modes() -> None:
    patch = r'''diff --git "a/src/\303\251.txt" "b/other/\303\251.txt"
rename from "src/\303\251.txt"
rename to "other/\303\251.txt"
diff --git a/src/blob b/src/blob
GIT binary patch
literal 0
HcmV?d00001
diff --git a/src/link b/src/link
new file mode 120000
--- /dev/null
+++ b/src/link
@@ -0,0 +1 @@
+target
\ No newline at end of file
diff --git a/src/run file b/src/run file
old mode 100644
new mode 100755
'''
    result = inspect_review_changes({'patch': patch}, SandboxPolicy(('src/**',)))
    assert {(f['code'], f['path']) for f in result['findings']} == {
        ('out_of_scope_write', 'other/é.txt'), ('binary_patch', 'src/blob'),
        ('symlink_mode', 'src/link'), ('executable_mode', 'src/run file'),
    }


def test_findings_and_large_input_are_bounded() -> None:
    paths = [f'outside-{i}.txt' for i in range(3000)]
    result: dict[str, Any] = inspect_review_changes({'untracked_files': paths, 'patch': 'é' * MAX_INSPECT_PATCH_BYTES},
                                                     SandboxPolicy(('in/**',)))
    assert not result['ok'] and result['warning_count'] <= 32
    assert result['findings'][-1]['code'] == 'inspection_incomplete'
    assert len(json.dumps(result)) < 8192


def test_incomplete_python_context_uses_structural_tokens() -> None:
    patch = '''--- a/src/check.py
+++ b/src/check.py
@@ -18,2 +18,3 @@
         item = cache[key]
+        result = subprocess.run(item)
     return item
'''
    [finding] = inspect_review_changes({'patch': patch})['findings']
    assert finding['code'] == 'risky_runtime_primitive' and finding['path'] == 'src/check.py'


def test_cut_hunk_does_not_report_partial_net_deletions() -> None:
    patch = '''--- a/test_f.py
+++ b/test_f.py
@@ -1,2 +1,2 @@
-assert check1()
-assert check2()
+assert check3()
'''
    [finding] = inspect_review_changes({'patch': patch, 'patch_truncated': True})['findings']
    assert finding['code'] == 'inspection_incomplete'
