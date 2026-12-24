"""Tests for SQL cache validate/describe and --output JSON file mode."""

import argparse
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import cli
import pytest
from cache import CacheManager
from commands._common import json_stdout_guard
from commands.scheduler import cmd_cache
from commands.screen import cmd_screen
from data_engine.sql_checks import describe_database, run_sql_checks


@pytest.fixture
def cache(tmp_path: Path) -> CacheManager:
    return CacheManager(tmp_path / "sql_checks.duckdb")


def test_sql_checks_clean_db(cache: CacheManager) -> None:
    cache.upsert_daily_price(
        [
            {
                "market": "A",
                "code": "600519",
                "date": "2025-05-15",
                "open": 1500.0,
                "high": 1520.0,
                "low": 1490.0,
                "close": 1510.0,
                "volume": 10000.0,
                "amount": 15100000.0,
            }
        ]
    )
    report = run_sql_checks(cache.engine, market="A")
    assert report["ok"] is True
    assert report["error_count"] == 0
    assert report["warn_count"] == 0
    assert report["issues"] == []


def test_sql_checks_detects_corrupted_rows(cache: CacheManager) -> None:
    future_date = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
    cache.engine.execute(
        "INSERT INTO daily_price "
        "(market, code, date, open, high, low, close, volume, amount) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("A", "600519", "2025-05-15", 10.0, 9.0, 11.0, 10.5, -5.0, 100.0),
    )
    cache.engine.execute(
        "INSERT INTO daily_price "
        "(market, code, date, open, high, low, close, volume, amount) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("HK", "00700", future_date, 400.0, 410.0, 395.0, 405.0, 1000.0, 405000.0),
    )
    cache.engine.execute(
        "INSERT INTO factor_snapshot "
        "(market, code, date, publish_date, market_cap) "
        "VALUES (?, ?, ?, ?, ?)",
        ("A", "600519", "2025-06-30", "2025-06-01", -100.0),
    )
    cache.engine.execute(
        "INSERT INTO stock_pool (market, code, name) VALUES ('A', '', '')"
    )

    report_a = run_sql_checks(cache.engine, market="A")
    assert report_a["ok"] is False
    checks_a = {item["check"]: item for item in report_a["issues"]}
    assert "daily_price.high_ge_low" in checks_a
    assert "daily_price.non_negative_volume" in checks_a
    assert "daily_price.no_future_dates" not in checks_a
    assert "factor_snapshot.non_negative_mcap" in checks_a
    assert "factor_snapshot.publish_after_report" in checks_a
    assert "stock_pool.non_empty_code" in checks_a

    report_hk = run_sql_checks(cache.engine, market="HK")
    checks_hk = {item["check"] for item in report_hk["issues"]}
    assert "daily_price.no_future_dates" in checks_hk


def test_describe_database_reports_tables_and_coverage(cache: CacheManager) -> None:
    cache.upsert_daily_price(
        [
            {
                "market": "A",
                "code": "600519",
                "date": "2025-05-15",
                "open": 1500.0,
                "high": 1520.0,
                "low": 1490.0,
                "close": 1510.0,
                "volume": 10000.0,
                "amount": 15100000.0,
            }
        ]
    )
    desc = describe_database(cache.engine)
    assert desc["table_count"] >= 10
    assert "daily_price" in desc["tables"]
    assert desc["tables"]["daily_price"]["row_count"] == 1
    assert any(c["name"] == "close" for c in desc["tables"]["daily_price"]["columns"])
    assert desc["coverage"]["daily_price"][0]["market"] == "A"
    assert desc["coverage"]["daily_price"][0]["max_date"] == "2025-05-15"


def test_cmd_cache_validate_strict_and_describe(
    cache: CacheManager, capsys: pytest.CaptureFixture[str]
) -> None:
    cache.engine.execute(
        "INSERT INTO daily_price "
        "(market, code, date, open, high, low, close, volume, amount) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("A", "600519", "2025-05-15", 10.0, 9.0, 11.0, 10.5, 100.0, 1000.0),
    )
    with patch("commands.scheduler.get_cache", return_value=cache):
        args_desc = argparse.Namespace(
            action="describe", json=True, format="json", output_dir="reports", output=""
        )
        with json_stdout_guard(True):
            cmd_cache(args_desc)
        desc_payload = json.loads(capsys.readouterr().out)
        assert "tables" in desc_payload

        args_val = argparse.Namespace(
            action="validate",
            market="A",
            strict=True,
            json=True,
            format="json",
            output_dir="reports",
            output="",
        )
        with pytest.raises(SystemExit) as exc_info:
            with json_stdout_guard(True):
                cmd_cache(args_val)
        assert exc_info.value.code == 1
        val_payload = json.loads(capsys.readouterr().out)
        assert val_payload["ok"] is False
        assert val_payload["error_count"] >= 1


def test_cli_parses_cache_validate_describe_and_output() -> None:
    noop = lambda *_a, **_k: None  # noqa: E731
    handlers = {
        name: noop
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
    parser = cli.build_parser(**handlers)
    args = parser.parse_args(
        [
            "cache",
            "validate",
            "--market",
            "A",
            "--strict",
            "--json",
            "--output",
            "a.json",
        ]
    )
    assert args.action == "validate"
    assert args.strict is True
    assert args.output == "a.json"
    args_desc = parser.parse_args(["cache", "describe", "--json"])
    assert args_desc.action == "describe"


def test_json_output_file_emits_compact_envelope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_file = tmp_path / "nested" / "screen.json"
    mock_candidates = [
        {"code": "600519", "name": "Moutai", "score": 88.0, "metrics": {"pe_ttm": 20}}
    ]
    with patch("commands.screen.DuckDBScreener") as mock_screener_cls:
        mock_screener = mock_screener_cls.return_value
        mock_screener.get_universe_readiness.return_value = {
            "market": "A",
            "cached_symbols": 100,
            "is_ready": True,
        }
        mock_screener.screen.return_value = mock_candidates
        args = argparse.Namespace(
            market="A",
            preset="low_vol",
            top=5,
            min_mcap=0.0,
            sector=None,
            to_portfolio=False,
            capital=1000000.0,
            track=False,
            json=True,
            format="json",
            output_dir=str(tmp_path),
            output=str(out_file),
        )
        with json_stdout_guard(True, output_path=str(out_file)):
            cmd_screen(args)

    stdout_payload = json.loads(capsys.readouterr().out)
    assert stdout_payload["output_path"] == str(out_file)
    assert stdout_payload["bytes"] > 0
    assert stdout_payload["summary"]["market"] == "A"
    assert stdout_payload["summary"]["candidates_count"] == 1
    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert written["candidates"] == mock_candidates
