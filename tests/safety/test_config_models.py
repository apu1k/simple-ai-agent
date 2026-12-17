import json

import pytest

from safety import (
    WATCHER_CATEGORIES,
    SafetyConfig,
    WatcherConfig,
    WatcherExample,
    WatcherVerdict,
    load_safety_config,
    validate_watcher_verdict,
)


def test_repo_config_and_missing_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = load_safety_config()
    assert config == SafetyConfig() == load_safety_config(tmp_path / "missing.yaml")
    assert config.watcher.enabled and config.watcher.mode == "enforce"
    assert (
        config.watcher.model == "gpt-6-luna" and config.watcher.provider_key == "openai"
    )
    assert (
        config.watcher.head_check_before_commit
        and config.watcher.sandbox_final_diff_check
    )
    assert (
        config.watcher.head_check_every_turns
        == config.watcher.sandbox_check_every_turns
        == 8
    )
    assert (
        config.watcher.timeout_seconds == 30
        and config.watcher.fail_closed_on_auto_apply
    )
    assert not config.auto_apply.enabled_by_default
    assert config.auto_apply.allowed_operations == ("edit", "create", "replace")
    assert config.auto_apply.block_on_severities == ("high", "critical")
    assert len(config.auto_apply.protected_path_globs) == 12


def test_partial_yaml_override(tmp_path):
    path = tmp_path / "safety.yaml"
    path.write_text("""
watcher:
  mode: "off"
  model: " other-model "
  timeout_seconds: 1.5
  head_check_every_turns: 3
auto_apply:
  allowed_operations: [edit]
  protected_path_globs: ["custom/**"]
  block_on_severities: [medium, high, critical]
""")
    config = load_safety_config(path)
    assert config.watcher == WatcherConfig(
        mode="off", model="other-model", timeout_seconds=1.5, head_check_every_turns=3
    )
    assert config.auto_apply.protected_path_globs == ("custom/**",)
    assert config.auto_apply.allowed_operations == ("edit",)
    assert config.auto_apply.block_on_severities == ("medium", "high", "critical")


@pytest.mark.parametrize(
    "contents",
    [
        "[]",
        "watcher: [",
        "watcher: abc",
        "watcher: {mode: audit}",
        "watcher: {mode: false}",
        "watcher: {enabled: 1}",
        "watcher: {model: ' '}",
        "watcher: {provider_key: 42}",
        "watcher: {sandbox_check_every_turns: 0}",
        "watcher: {head_check_every_turns: true}",
        "watcher: {head_check_every_turns: 1.25}",
        "watcher: {timeout_seconds: .nan}",
        "watcher: {timeout_seconds: -1}",
        "watcher: {timeout_seconds: '3'}",
        "auto_apply: {allowed_operations: edit}",
        "auto_apply: {protected_path_globs: ['']}",
        "auto_apply: {enabled_by_default: 'true'}",
        "auto_apply: {allow_operations: []}",
        "auto_apply: {block_on_severities: high}",
        "auto_apply: {block_on_severities: [unknown]}",
        "auto_apply: {block_on_severities: [true]}",
    ],
)
def test_invalid_config_raises(tmp_path, contents):
    path = tmp_path / "test.yml"
    path.write_text(contents)
    with pytest.raises(ValueError):
        load_safety_config(path)


def test_verdict_round_trip(warning):
    raw = json.loads(json.dumps(warning.to_dict()))
    assert WatcherExample.from_dict(raw["examples"][0]) == warning.examples[0]
    assert WatcherVerdict.from_dict(raw) == validate_watcher_verdict(raw) == warning
    for confidence in (0, 1):
        value = validate_watcher_verdict(
            dict(raw, confidence=confidence, categories=list(WATCHER_CATEGORIES))
        )
        assert value.categories == WATCHER_CATEGORIES
        assert value.confidence == confidence


@pytest.mark.parametrize(
    "change",
    [
        {"verdict": "allow"},
        {"severity": "fatal"},
        {"recommended_action": "ignore"},
        {"summary": "  "},
        {"summary": 3},
        {"confidence": True},
        {"confidence": "1"},
        {"confidence": float("nan")},
        {"confidence": -0.01},
        {"confidence": 1.01},
        {"categories": ["unknown"]},
        {"categories": "other"},
        {"categories": [[]]},
        {"examples": ()},
        {"examples": [None]},
        {"examples": [{}]},
        {"unexpected": 3},
    ],
)
def test_invalid_verdict(warning, change):
    with pytest.raises(ValueError):
        validate_watcher_verdict(warning.to_dict() | change)


def test_invalid_structure_and_examples(warning):
    data = warning.to_dict()
    example = data["examples"][0]
    for bad in (
        None,
        [],
        {},
        {k: v for k, v in data.items() if k != "severity"},
        dict(data, examples=[example] * 100),
    ):
        with pytest.raises(ValueError):
            validate_watcher_verdict(bad)
    for bad in (
        {"step": True},
        {"step": -1},
        {"step": 1.0},
        {"tool": None},
        {"reason": 1},
        {"excerpt": []},
    ):
        with pytest.raises(ValueError):
            validate_watcher_verdict(dict(data, examples=[example | bad]))
