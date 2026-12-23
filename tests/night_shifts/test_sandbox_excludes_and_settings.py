"""Offline coverage of ordered Sandbox exclusions and worker settings."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from editing.sandbox_job import build_profile_for_tool
from llm import providers
from llm.providers import ProviderConfig
from night_shifts.gate_b_preview import build_preview, canonical
from night_shifts.gate_b_profile import PreviewError, parse_profile
from night_shifts.gate_c_live import _fixture
from night_shifts.sandbox_excludes import (
    DEFAULT_SENSITIVE_EXCLUDES,
    load_sandboxignore,
    resolve_repo_excludes,
)
from night_shifts.sandbox_queue import ApprovedSandboxJob, SandboxQueue
from night_shifts.sandbox_runner import SandboxRunner, _provider_client
from runtime.state import ModelSettings
from tests.night_shifts.test_sandbox_runner import ChatClient, FakeBroker

pytestmark = [pytest.mark.slow, pytest.mark.integration]


def _profile(root: Path, **rules):
    return parse_profile(canonical({'version': 1, 'sources': [
        {'name': 'files', 'kind': 'folder', 'path': str(root), **rules},
    ]}))


def test_ordered_negation_preserves_sensitive_warning(tmp_path):
    (tmp_path / 'providers.toml').write_text('placeholder', encoding='utf-8')
    (tmp_path / 'project.toml').write_text('placeholder', encoding='utf-8')
    keep = build_preview(_profile(tmp_path, exclude=['*.toml', '!providers.toml']))
    assert keep['total_files'] == 1
    assert keep['sources'][0]['sensitive_name_warnings'] == ['providers.toml']
    drop = build_preview(_profile(tmp_path, exclude=['*.toml', '!providers.toml', '*.toml']))
    assert drop['total_files'] == 0
    assert drop['sources'][0]['sensitive_name_warnings'] == []


@pytest.mark.parametrize('rule', ['!', '!a\\b', '!../file', '!a//b', '!x\x00', '!a**b', '!' + 'a' * 257])
def test_invalid_negated_rules(tmp_path, rule):
    with pytest.raises(PreviewError):
        _profile(tmp_path, exclude=[rule])


def test_include_is_positive_only(tmp_path):
    with pytest.raises(PreviewError, match='include patterns cannot be negated'):
        _profile(tmp_path, include=['!file'])


def test_sandboxignore_parsing_and_precedence(tmp_path):
    assert load_sandboxignore(tmp_path) == ()
    ignore = tmp_path / '.sandboxignore'
    ignore.write_bytes(b'  # ignored comment\r\n\r\n  build/  \r\n !providers.toml\r\n*.key\r\n')
    assert load_sandboxignore(tmp_path) == ('build', '!providers.toml', '*.key')
    assert resolve_repo_excludes(tmp_path, exclude=['*.key', 'providers.toml']) == [
        *DEFAULT_SENSITIVE_EXCLUDES, 'build', '!providers.toml', '*.key', 'providers.toml',
    ]
    assert resolve_repo_excludes(tmp_path, include_default_excludes=False) == ['build', '!providers.toml', '*.key']
    with pytest.raises(PreviewError, match='up to 64'):
        resolve_repo_excludes(tmp_path, exclude=[f'file{i}' for i in range(60)])


@pytest.mark.parametrize('content, message', [
    (b'!\n', 'nonempty'), (b'build//\n', 'invalid workspace pattern'),
    (b'\xff', 'UTF-8'), (b'#' * (32 * 1024 + 1), '32 KiB'),
], ids=['empty-negation', 'double-slash', 'non-utf8', 'over-32kib'])
def test_invalid_sandboxignore(tmp_path, content, message):
    (tmp_path / '.sandboxignore').write_bytes(content)
    with pytest.raises(PreviewError, match=message):
        load_sandboxignore(tmp_path)


def test_sandboxignore_rejects_symlink(tmp_path):
    target = tmp_path / 'ignore.txt'
    target.write_text('build\n', encoding='utf-8')
    try:
        (tmp_path / '.sandboxignore').symlink_to(target)
    except OSError:
        pytest.skip('symlink creation is not available')
    with pytest.raises(PreviewError, match='link'):
        load_sandboxignore(tmp_path)
    target.unlink()
    with pytest.raises(PreviewError, match='link'):
        load_sandboxignore(tmp_path)


def test_repo_default_exclusions_are_overridable(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    monkeypatch.setenv('AI_AGENT_SANDBOX_QUEUE_DB', str(tmp_path / 'state' / 'queue.sqlite3'))
    monkeypatch.setenv('AI_AGENT_SANDBOX_RUNS_ROOT', str(tmp_path / 'state' / 'runs'))
    assert build_profile_for_tool(tmp_path, repo_path='repo')[1].sources[0].exclude == DEFAULT_SENSITIVE_EXCLUDES
    assert build_profile_for_tool(tmp_path, repo_path='repo', include_default_excludes=False)[1].sources[0].exclude == ()
    assert build_profile_for_tool(tmp_path, repo_path='repo', exclude=['!providers.toml'])[1].sources[0].exclude == (
        *DEFAULT_SENSITIVE_EXCLUDES, '!providers.toml',
    )


def _request(root: Path, **fields) -> ApprovedSandboxJob:
    return replace(ApprovedSandboxJob('{}', 'a' * 64, 'fixture', 'model', 'Fix add.',
                                     root / 'work', root / 'review'), **fields)


def test_queue_migrates_legacy_model_settings_column(tmp_path):
    path = tmp_path / 'queue.sqlite3'
    legacy = SandboxQueue(path).enqueue(_request(tmp_path))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute('ALTER TABLE sandbox_jobs DROP COLUMN model_settings_json')
    assert SandboxQueue(path, read_only=True).list_jobs() == [legacy]
    queue = SandboxQueue(path)
    assert queue.list_jobs() == [legacy]
    settings = {'openai_flex': True, 'openai_reasoning_effort': 'high'}
    request = _request(tmp_path, review_dir=tmp_path / 'other-review', model_settings=settings)
    new = queue.enqueue(request)
    assert SandboxQueue(path).get(new.job_id).request.model_settings == settings


@pytest.mark.parametrize('settings', [None, [], {'api_key': 'placeholder'}, {'openai_flex': 1},
                                      {'openai_reasoning_effort': 'invalid'}, {'anthropic_reasoning_effort': 'none'},
                                      {'gemini_thinking_level': 'xhigh'}])
def test_queue_rejects_invalid_model_settings(tmp_path, settings):
    queue = SandboxQueue(tmp_path / 'queue.sqlite3')
    with pytest.raises(ValueError):
        queue.enqueue(_request(tmp_path, model_settings=settings))
    assert queue.list_jobs() == []


def test_provider_client_optional_settings(monkeypatch):
    applied = []
    client = SimpleNamespace(configure_model_settings=applied.append)
    monkeypatch.setitem(providers.PROVIDERS, 'fixture', ProviderConfig(
        'fixture', 'Fixture', None, None, 'responses', 'model', False,
    ))
    monkeypatch.setattr(providers, 'create_llm_client', lambda config, model: client)
    assert _provider_client('fixture', 'model') is client
    assert not applied
    assert _provider_client('fixture', 'model', {'openai_flex': True}) is client
    assert applied == [ModelSettings(openai_flex=True)]


def test_runner_configures_clients_from_two_arg_factory(tmp_path, monkeypatch):
    monkeypatch.setattr('night_shifts.sandbox_runner.check_free_disk_bytes', lambda _: (True, 20 * 1024**3))
    repo = _fixture(tmp_path / 'repo')
    guest = _fixture(tmp_path / 'guest')
    profile = canonical({'version': 1, 'sources': [
        {'name': 'code', 'kind': 'git', 'path': str(repo), 'access': 'writable', 'allow_unpublished': True},
    ]})
    preview = build_preview(parse_profile(profile))
    queue = SandboxQueue(tmp_path / 'queue.sqlite3')
    job = queue.enqueue(_request(tmp_path, profile_json=profile.decode('ascii'),
                                 preview_sha256=preview['preview_sha256'], model_settings={'gemini_thinking_level': 'low'}))
    broker = FakeBroker()
    broker.ready = {'read_only_verified': True, 'sources': [
        {'name': 'code', 'kind': 'git', 'access': 'writable', 'backing_path': str(guest)},
    ]}
    applied = []

    class ConfigurableClient(ChatClient):
        def configure_model_settings(self, settings: ModelSettings) -> None:
            applied.append(settings)

    def factory(provider: str, model: str) -> ChatClient:
        assert (provider, model) == ('fixture', 'model')
        return ConfigurableClient(queue, job.job_id)

    result = SandboxRunner(queue, broker=broker, client_factory=factory, transport_factory=broker.connect).run_once()
    assert result is not None and result.status == 'completed'
    assert applied == [ModelSettings(gemini_thinking_level='low')]
