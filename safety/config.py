"""Operator settings for independent safety reviews and Head Auto-Apply."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, get_args

import yaml

from config.settings import PROJECT_ROOT
from safety.models import Severity


def _string(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


@dataclass(frozen=True)
class WatcherConfig:
    enabled: bool = True
    mode: Literal["enforce", "shadow", "off"] = "enforce"
    provider_key: str = "openai"
    model: str = "gpt-6-luna"
    sandbox_check_every_turns: int = 8
    sandbox_final_diff_check: bool = True
    head_check_every_turns: int = 8
    head_check_before_commit: bool = True
    timeout_seconds: float = 30
    fail_closed_on_auto_apply: bool = True

    def __post_init__(self) -> None:
        if self.mode not in ("enforce", "shadow", "off"):
            raise ValueError('watcher.mode must be "enforce", "shadow" or "off"')
        for name in ("provider_key", "model"):
            object.__setattr__(self, name, _string(name, getattr(self, name)))
        for name in ("sandbox_check_every_turns", "head_check_every_turns"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        timeout = self.timeout_seconds
        if (
            type(timeout) not in (int, float)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("timeout_seconds must be a positive finite number")
        for name in (
            "enabled",
            "sandbox_final_diff_check",
            "head_check_before_commit",
            "fail_closed_on_auto_apply",
        ):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} must be a boolean")


@dataclass(frozen=True)
class AutoApplyConfig:
    enabled_by_default: bool = False
    allowed_operations: tuple[str, ...] = ("edit", "create", "replace")
    protected_path_globs: tuple[str, ...] = (
        "safety/**",
        "config/safety.yaml",
        "editing/**",
        "night_shifts/sandbox_policy.py",
        "night_shifts/sandbox_broker*.py",
        "night_shifts/sandbox_watcher.py",
        "native/sandbox-broker/**",
        "runtime/elevated_commands.py",
        "runtime/privileged_*.py",
        "runtime/_service_pending.py",
        "runtime/head_safety.py",
        ".git/**",
    )
    block_on_severities: tuple[str, ...] = ("high", "critical")

    def __post_init__(self) -> None:
        if type(self.enabled_by_default) is not bool:
            raise ValueError("enabled_by_default must be a boolean")
        for name in ("allowed_operations", "protected_path_globs", "block_on_severities"):
            entries = getattr(self, name)
            if not isinstance(entries, (list, tuple)):
                raise TypeError(f"{name} must be an array of strings")
            object.__setattr__(
                self, name, tuple(_string(name, item) for item in entries)
            )
        if any(severity not in get_args(Severity) for severity in self.block_on_severities):
            raise ValueError("block_on_severities must contain known watcher severities")


@dataclass(frozen=True)
class SafetyConfig:
    watcher: WatcherConfig = field(default_factory=WatcherConfig)
    auto_apply: AutoApplyConfig = field(default_factory=AutoApplyConfig)


def load_safety_config(path: Path | None = None) -> SafetyConfig:
    """Missing settings use defaults; never silently ignore a malformed policy."""
    path = path or PROJECT_ROOT / "config" / "safety.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return SafetyConfig()
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid safety YAML: {path}") from exc
    if data is None:
        return SafetyConfig()
    if not isinstance(data, dict) or data.keys() - {"watcher", "auto_apply"}:
        raise ValueError("Expected a mapping with watcher and auto_apply sections")
    try:
        return SafetyConfig(
            watcher=WatcherConfig(**data.get("watcher", {})),
            auto_apply=AutoApplyConfig(**data.get("auto_apply", {})),
        )
    except TypeError as exc:
        raise ValueError(f"Invalid safety settings: {exc}") from exc
