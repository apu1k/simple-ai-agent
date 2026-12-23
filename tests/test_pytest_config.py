"""Guard the test tiers and keep parallel execution opt-in."""

import shlex
import tomllib
from pathlib import Path


def test_pytest_config_registers_tiers_without_requiring_xdist():
    config_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    with config_path.open("rb") as config_file:
        options = tomllib.load(config_file)["tool"]["pytest"]["ini_options"]

    markers = {entry.split(":", 1)[0].strip() for entry in options["markers"]}
    assert {"slow", "integration"} <= markers

    addopts = options.get("addopts", [])
    if isinstance(addopts, str):
        addopts = shlex.split(addopts)
    assert not any(
        arg.startswith("-n") or arg.split("=", 1)[0] == "--numprocesses"
        for arg in addopts
    )
