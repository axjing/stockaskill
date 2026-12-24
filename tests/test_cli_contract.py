"""Parser-level contract tests for documented CLI surfaces."""

import json
import shlex
from pathlib import Path
from typing import Callable

import cli
import pytest
from workflow_runner import _default_workflows_dir, list_workflow_manifests


def _noop(*_args: object, **_kwargs: object) -> None:
    """Handler stub used to construct an isolated parser."""


def _parser():
    handlers: dict[str, Callable[..., None]] = {
        name: _noop
        for name in (
            "cmd_route",
            "cmd_workflow",
            "cmd_scorecard",
            "cmd_thesis",
            "cmd_theme_scan",
            "cmd_diagnose",
            "cmd_screen",
            "cmd_portfolio",
            "cmd_market_regime",
            "cmd_risk_alert",
            "cmd_fetch",
            "cmd_sync",
            "cmd_status",
            "cmd_backtest",
            "cmd_scheduler",
            "cmd_cache",
            "cmd_track",
        )
    }
    return cli.build_parser(**handlers)


DOCUMENTED_COMMANDS = [
    ["route", "找机会", "--market", "A"],
    ["recommend", "复核 600519", "--market", "A"],
    ["workflow", "list"],
    ["workflow", "run", "market-regime-daily", "--market", "A"],
    ["scorecard", "thesis", "--code", "600519", "--market", "A"],
    ["thesis", "capture", "600519", "--market", "A"],
    ["thesis", "check", "--market", "A"],
    ["theme-scan", "AI基础设施", "--market", "A"],
    ["diagnose", "600519", "--market", "A", "--level", "deep"],
    ["screen", "--market", "A", "--preset", "low_vol", "--top", "10"],
    ["portfolio", "--optimize", "--market", "A", "--top-k", "5"],
    ["market-regime", "--market", "A"],
    ["backtest", "--market", "A"],
    ["fetch", "pool", "--market", "A"],
    ["sync", "update", "600519", "--market", "A"],
    ["status", "data", "symbol", "600519", "--market", "A", "--json"],
    ["cache", "stats", "--json"],
    ["track", "start", "600519", "--price", "100", "--market", "A"],
    ["track", "status", "--json"],
    ["track", "check", "--market", "A"],
    ["track", "close", "abc", "--json"],
    ["scheduler", "--run-now"],
    ["daily-check", "--market", "A", "--skip-sync", "--json"],
    ["portfolio", "--optimize", "--market", "A", "--track"],
]


@pytest.mark.parametrize("argv", DOCUMENTED_COMMANDS)
def test_documented_commands_parse(argv: list[str]) -> None:
    """Every command shown in docs must be accepted by the real parser."""
    _parser().parse_args(argv)


REMOVED_COMMANDS = ["scan", "analyze", "alpha", "deep-diagnose", "portfolio-enhanced"]


@pytest.mark.parametrize("command", REMOVED_COMMANDS)
def test_removed_commands_are_rejected(command: str) -> None:
    """Removed commands must not silently reappear in the CLI surface."""
    with pytest.raises(SystemExit):
        _parser().parse_args([command, "--market", "A"])


def test_track_defaults_are_percent_units() -> None:
    """CLI defaults are percentages; handlers convert them to fractions."""
    args = _parser().parse_args(
        ["track", "start", "600519", "--price", "100", "--market", "A"]
    )
    assert args.stop_loss == 15.0
    assert args.take_profit == 30.0


def test_json_flag_available_on_status_fetch_and_scheduler() -> None:
    """JSON output must be available on every documented command family."""
    parser = _parser()
    for argv in (
        ["status", "data", "symbol", "600519", "--json"],
        ["fetch", "pool", "--market", "A", "--json"],
        ["scheduler", "--run-now", "--json"],
    ):
        assert parser.parse_args(argv).json is True


def test_workflow_manifest_commands_resolve_to_registered_parsers() -> None:
    """Every command emitted by a manifest must be a registered subcommand."""
    parser = _parser()
    subcommands = next(
        (
            set(action.choices)
            for action in parser._actions
            if action.dest == "command" and action.choices
        ),
        set(),
    )
    assert subcommands, "root parser has no subcommands"
    for name in list_workflow_manifests():
        manifest_path = _default_workflows_dir() / f"{name}.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for step in manifest.get("steps", []):
            tokens = shlex.split(str(step.get("command", "")))
            command = next(
                (
                    token
                    for token in tokens
                    if token not in ("python", "python3") and not token.endswith(".py")
                ),
                "",
            )
            assert command in subcommands, f"{name}: {command} is not registered"


def test_python_version_guard_is_shared() -> None:
    """The version guard has one implementation used by CLI and validator."""
    import cli
    import python_compat
    import validate_skill

    assert python_compat.require_supported_python.__module__ == "python_compat"
    cli._require_supported_python()
    assert not hasattr(validate_skill, "_require_supported_python")


def test_manifest_files_use_json_extension() -> None:
    """Manifest files are real JSON, not YAML-disguised files."""
    base = Path(_default_workflows_dir())
    assert list(base.glob("*.yaml")) == []
    assert list_workflow_manifests()
    for manifest in base.glob("*.json"):
        json.loads(manifest.read_text(encoding="utf-8"))
