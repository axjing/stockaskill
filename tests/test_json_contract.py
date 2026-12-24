"""Tests for pure JSON stdout contract across CLI commands."""

import json
import sys
from unittest.mock import MagicMock, patch


def test_json_stdout_purity_cache_stats(capsys):
    import run

    mock_cache = MagicMock()
    mock_cache.stats.return_value = {"db_size_mb": 1.2, "daily_price": 100}
    with (
        patch("commands.scheduler.get_cache", return_value=mock_cache),
        patch("commands.scheduler.is_api_limit_exhausted", return_value=False),
        patch("commands._common.save_report"),
        patch.object(sys, "argv", ["run.py", "cache", "stats", "--json"]),
    ):
        run.main()

    out = capsys.readouterr().out.strip()
    parsed = json.loads(out)
    assert parsed["daily_price"] == 100


def test_json_stdout_purity_market_regime(capsys):
    import run

    mock_regime = {
        "market": "A",
        "posture": "neutral",
        "posture_label": "中性",
        "score": 55.0,
        "risk_budget": 0.6,
        "new_positions_allowed": True,
        "reasons": ["sample reason"],
    }
    with (
        patch("commands.market_regime.analyze_market_regime", return_value=mock_regime),
        patch(
            "commands.market_regime.format_market_regime_summary",
            return_value="# md",
        ),
        patch("commands._common.save_report"),
        patch.object(sys, "argv", ["run.py", "market-regime", "A", "--json"]),
    ):
        run.main()

    out = capsys.readouterr().out.strip()
    parsed = json.loads(out)
    assert parsed["posture"] == "neutral"
    assert parsed["risk_budget"] == 0.6


def test_json_stdout_purity_diagnose(capsys):
    import run

    mock_report = {
        "code": "600519",
        "market": "A",
        "final_decision": {"signal": "HOLD", "adjusted_score": 58.0},
    }
    with (
        patch("advisor.diagnosis.StockDiagnosis") as mock_diag_cls,
        patch("commands.analyze.format_diagnosis_summary", return_value="# md"),
        patch("commands._common.save_report"),
        patch.object(sys, "argv", ["run.py", "diagnose", "600519", "--json"]),
    ):
        mock_diag_cls.return_value.full_report.return_value = mock_report
        run.main()

    out = capsys.readouterr().out.strip()
    parsed = json.loads(out)
    assert parsed["code"] == "600519"
    assert parsed["final_decision"]["signal"] == "HOLD"


def test_removed_redundant_commands_rejected():
    import pytest
    import run

    for bad_cmd in (
        "scan",
        "alpha",
        "analyze",
        "deep-diagnose",
        "refresh-scan",
        "portfolio-enhanced",
        "backtest-enhanced",
    ):
        with (
            patch.object(sys, "argv", ["run.py", bad_cmd]),
            pytest.raises(SystemExit),
        ):
            run.main()


def test_json_stdout_purity_daily_check(capsys):
    import run

    mock_regime = {
        "market": "A",
        "posture": "neutral",
        "posture_label": "中性",
        "score": 52.0,
        "risk_budget": 0.6,
        "new_positions_allowed": True,
    }
    with (
        patch("commands.scheduler.cfg_get", return_value=["600519"]),
        patch("commands.scheduler.is_api_limit_exhausted", return_value=False),
        patch("commands.scheduler._safe_market_regime", return_value=mock_regime),
        patch("tracker.list_trackings", return_value=[]),
        patch("tracker.check_trackings", return_value=[]),
        patch("thesis_memory.check_active_theses", return_value=[]),
        patch(
            "advisor.diagnosis.StockDiagnosis.full_report",
            return_value={
                "final_decision": {"signal": "HOLD", "adjusted_score": 55.0},
                "technical": {"current_price": 1500.0},
                "confidence": {"level": "medium"},
            },
        ),
        patch("commands._common.save_report"),
        patch.object(
            sys, "argv", ["run.py", "daily-check", "--skip-sync", "--json"]
        ),
    ):
        run.main()

    out = capsys.readouterr().out.strip()
    parsed = json.loads(out)
    assert parsed["market"] == "A"
    assert parsed["watchlist"][0]["code"] == "600519"
    assert parsed["regime"]["risk_budget"] == 0.6
