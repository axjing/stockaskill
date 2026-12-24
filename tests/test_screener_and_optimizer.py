"""Tests for DuckDBScreener and TargetPortfolioOptimizer."""

from unittest.mock import MagicMock, patch

from advisor.screener_duckdb import DuckDBScreener
from portfolio.target_optimizer import TargetPortfolioOptimizer


class TestDuckDBScreener:
    """Unit tests for DuckDBScreener."""

    @patch("advisor.screener_duckdb.get_cache")
    def test_screen_momentum(self, mock_get_cache):
        mock_cache = MagicMock()
        mock_engine = MagicMock()
        mock_engine.fetchall.return_value = [
            {
                "code": "600519",
                "name": "贵州茅台",
                "sector": "消费",
                "industry": "白酒",
                "market_cap": 20000.0,
                "latest_date": "2026-10-30",
                "current_price": 1800.0,
                "ret_20d": 0.05,
                "ret_60d": 0.15,
                "ret_120d": 0.25,
                "score": 0.19,
            }
        ]
        mock_cache.engine = mock_engine
        mock_get_cache.return_value = mock_cache

        screener = DuckDBScreener()
        res = screener.screen(market="A", preset="momentum_enhanced", top_n=5)
        assert len(res) == 1
        assert res[0]["code"] == "600519"
        assert res[0]["score"] == 69.0
        assert res[0]["metrics"]["ret_weighted_pct"] == 19.0
        assert "ret_60d" in res[0]["metrics"]

    @patch("advisor.screener_duckdb.get_cache")
    def test_screen_min_mcap_converts_yi_to_yuan(self, mock_get_cache):
        mock_cache = MagicMock()
        mock_engine = MagicMock()
        mock_engine.fetchall.side_effect = [
            [{"max_date": "2026-10-30"}],
            [{"max_snap": None}],
            [{"max_date": "2026-10-30"}],
            [{"max_snap": None}],
            [{"max_date": "2026-10-30"}],
            [{"max_date": "2026-10-30"}],
            [],
        ]
        mock_cache.engine = mock_engine
        mock_get_cache.return_value = mock_cache

        screener = DuckDBScreener()
        screener.screen(
            market="A", preset="momentum_enhanced", top_n=5, min_mcap=100.0
        )
        last_call = mock_engine.fetchall.call_args_list[-1]
        assert 100.0 * 1e8 in last_call[0][1]

    @patch("advisor.screener_duckdb.get_cache")
    def test_screen_bridges_to_market_scan_snapshot(self, mock_get_cache):
        mock_cache = MagicMock()
        mock_engine = MagicMock()
        mock_engine.fetchall.side_effect = [
            [{"max_date": "2026-10-30"}],
            [{"max_snap": None}],  # factor_daily_snapshot empty
            [{"max_date": "2026-10-30"}],
            [{"max_snap": "2026-10-30"}],  # market_scan_snapshot fresh
            [{"max_date": "2026-10-30"}],
            [{"cnt": 120}],
            [
                {
                    "code": "600519",
                    "name": "贵州茅台",
                    "sector": "消费",
                    "industry": "白酒",
                    "market_cap": 2e12,
                    "latest_date": "2026-10-30",
                    "current_price": 1800.0,
                    "pe_ttm": 25.0,
                    "pb": 8.0,
                    "roe": 0.25,
                    "f_score": 8,
                    "score": 82.5,
                }
            ],
        ]
        mock_cache.engine = mock_engine
        mock_get_cache.return_value = mock_cache

        screener = DuckDBScreener()
        res = screener.screen(market="A", preset="momentum_enhanced", top_n=5)
        assert len(res) == 1
        assert res[0]["source"] == "market_scan_snapshot"
        assert res[0]["score"] == 82.5

    @patch("advisor.screener_duckdb.get_cache")
    def test_screen_low_vol(self, mock_get_cache):
        mock_cache = MagicMock()
        mock_engine = MagicMock()
        mock_engine.fetchall.return_value = [
            {
                "code": "600900",
                "name": "长江电力",
                "sector": "公用事业",
                "industry": "电力",
                "market_cap": 6000.0,
                "latest_date": "2026-10-30",
                "current_price": 28.0,
                "ann_vol": 0.15,
                "score": 6.6,
            }
        ]
        mock_cache.engine = mock_engine
        mock_get_cache.return_value = mock_cache

        screener = DuckDBScreener()
        res = screener.screen(market="A", preset="low_vol", top_n=5)
        assert len(res) == 1
        assert res[0]["code"] == "600900"
        assert res[0]["metrics"]["annualized_vol"] == 15.0


class TestTargetPortfolioOptimizer:
    """Unit tests for TargetPortfolioOptimizer."""

    @patch("portfolio.target_optimizer.DuckDBScreener")
    @patch("portfolio.target_optimizer.get_cache")
    def test_insufficient_candidates(self, mock_get_cache, mock_screener_cls):
        mock_screener = MagicMock()
        mock_screener.screen.return_value = [{"code": "600519", "name": "贵州茅台"}]
        mock_screener_cls.return_value = mock_screener

        opt = TargetPortfolioOptimizer()
        res = opt.optimize(target_cagr=0.08, max_drawdown_limit=0.05, top_k=5)
        assert res["success"] is False
        assert "Candidate pool size" in res["message"]

    @patch("portfolio.target_optimizer.DuckDBScreener")
    @patch("portfolio.target_optimizer.get_cache")
    def test_optimization_success(self, mock_get_cache, mock_screener_cls):
        mock_screener = MagicMock()
        mock_screener.screen.side_effect = [
            [
                {"code": f"60000{i}", "name": f"Stock{i}", "current_price": 10.0}
                for i in range(1, 4)
            ],
            [
                {"code": f"60000{i}", "name": f"Stock{i}", "current_price": 10.0}
                for i in range(4, 7)
            ],
        ]
        mock_screener_cls.return_value = mock_screener

        mock_cache = MagicMock()
        mock_engine = MagicMock()
        mock_rows = []
        for day in range(1, 70):
            d_str = f"2025-01-{day:02d}" if day <= 31 else f"2025-02-{day - 31:02d}"
            for i in range(1, 6):
                # Gentle upward drift for test
                mock_rows.append(
                    {
                        "code": f"60000{i}",
                        "date": d_str,
                        "close": 10.0 + (day * 0.05 * (i % 2 + 1)),
                    }
                )
        mock_engine.fetchall.return_value = mock_rows
        mock_cache.engine = mock_engine
        mock_get_cache.return_value = mock_cache

        opt = TargetPortfolioOptimizer()
        res = opt.optimize(
            target_cagr=0.05,
            max_drawdown_limit=0.10,
            top_k=5,
            market="A",
            lookback_years=2,
        )
        assert res["success"] is True
        assert len(res["allocation"]["holdings"]) == 5
        assert res["performance"]["in_sample_cagr"] > 0
        assert "oos_cagr" in res["performance"]
        assert "feasible" in res["performance"]


class TestScreenToPortfolioPipeline:
    """Test the end-to-end screen -> portfolio -> track pipeline command."""

    @patch("portfolio.builder.get_kline", return_value=[])
    @patch("commands.screen._save_report")
    @patch("commands.screen.DuckDBScreener")
    def test_cmd_screen_to_portfolio(
        self, mock_screener_cls, mock_save_report, mock_get_kline
    ):
        import argparse

        from commands.screen import cmd_screen

        mock_screener = MagicMock()
        mock_screener.screen.return_value = [
            {
                "code": "600519",
                "name": "贵州茅台",
                "score": 85.0,
                "current_price": 20.0,
                "metrics": {"ret_60d": 15.0},
            },
            {
                "code": "000858",
                "name": "五粮液",
                "score": 80.0,
                "current_price": 15.0,
                "metrics": {"ret_60d": 10.0},
            },
        ]
        mock_screener_cls.return_value = mock_screener

        args = argparse.Namespace(
            market="A",
            preset="momentum_enhanced",
            top=2,
            min_mcap=0.0,
            sector=None,
            to_portfolio=True,
            capital=500000.0,
            track=False,
            output_dir="reports",
            format="json",
        )

        cmd_screen(args)
        mock_save_report.assert_called_once()
        saved_data = mock_save_report.call_args[1]["data"]
        assert "portfolio" in saved_data
        assert "trade_tickets" in saved_data
        assert len(saved_data["trade_tickets"]) == 2

    @patch("commands.screen.DuckDBScreener")
    def test_cmd_screen_json_flag_stdout_is_pure_json(self, mock_screener_cls, capsys):
        import argparse
        import json

        from commands.screen import cmd_screen

        mock_screener = MagicMock()
        mock_screener.screen.return_value = [
            {
                "code": "600519",
                "name": "贵州茅台",
                "score": 85.0,
                "current_price": 20.0,
                "metrics": {"ret_60d": 15.0},
            }
        ]
        mock_screener_cls.return_value = mock_screener

        args = argparse.Namespace(
            market="A",
            preset="momentum_enhanced",
            top=1,
            min_mcap=0.0,
            sector=None,
            to_portfolio=False,
            capital=1000000.0,
            track=False,
            output_dir="reports",
            format="both",
            json=True,
        )

        cmd_screen(args)
        out = capsys.readouterr().out.strip()
        parsed = json.loads(out)
        assert parsed["market"] == "A"
        assert parsed["count"] == 1
        assert parsed["candidates"][0]["code"] == "600519"


class TestDuckDBScreenerRealEngine:
    """Integration tests against a real temporary DuckDB database."""

    def test_excludes_st_stale_and_illiquid_stocks(self, tmp_path):
        from datetime import datetime, timedelta

        from data_engine.duckdb_engine import DuckDBEngine

        engine = DuckDBEngine(str(tmp_path / "screener_test.duckdb"))
        base = datetime(2026, 1, 1)
        dates = [(base + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(150)]

        pool_rows = [
            {"market": "A", "code": "600519", "name": "贵州茅台", "is_active": 1},
            {"market": "A", "code": "000001", "name": "*ST测试", "is_active": 1},
            {"market": "A", "code": "000002", "name": "停牌股", "is_active": 1},
            {"market": "A", "code": "000003", "name": "低流动性", "is_active": 1},
        ]
        engine.upsert_named("stock_pool", pool_rows, ["market", "code"])

        price_rows = []
        for idx, d in enumerate(dates):
            px = 10.0 + idx * 0.1
            # Active liquid stock
            price_rows.append(
                {
                    "market": "A",
                    "code": "600519",
                    "date": d,
                    "close": px,
                    "amount": 50_000_000.0,
                }
            )
            # ST stock
            price_rows.append(
                {
                    "market": "A",
                    "code": "000001",
                    "date": d,
                    "close": px * 1.2,
                    "amount": 50_000_000.0,
                }
            )
            # Stale/suspended stock (stops 25 days before latest market date)
            if idx < len(dates) - 25:
                price_rows.append(
                    {
                        "market": "A",
                        "code": "000002",
                        "date": d,
                        "close": px * 1.3,
                        "amount": 50_000_000.0,
                    }
                )
            # Illiquid stock
            price_rows.append(
                {
                    "market": "A",
                    "code": "000003",
                    "date": d,
                    "close": px * 1.4,
                    "amount": 1_000_000.0,
                }
            )
        engine.upsert_named("daily_price", price_rows, ["market", "code", "date"])

        mock_cache = MagicMock()
        mock_cache.engine = engine
        with patch("advisor.screener_duckdb.get_cache", return_value=mock_cache):
            screener = DuckDBScreener()
            res = screener.screen(market="A", preset="momentum_enhanced", top_n=10)
            readiness = screener.get_universe_readiness(market="A")

        codes = [r["code"] for r in res]
        assert codes == ["600519"]
        assert readiness["cached_symbols"] == 4
        assert readiness["is_ready"] is False

    def test_slsqp_optimizer_outputs_weights_oos_and_tickets(self, tmp_path):
        from datetime import datetime, timedelta

        from data_engine.duckdb_engine import DuckDBEngine

        engine = DuckDBEngine(str(tmp_path / "opt_test.duckdb"))
        base = datetime(2025, 1, 1)
        dates = [(base + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(180)]

        mock_screener = MagicMock()
        mock_screener._get_latest_market_date.return_value = dates[-1]
        mock_screener.screen.side_effect = [
            [
                {"code": f"60000{i}", "name": f"Stock{i}", "current_price": 20.0}
                for i in range(1, 4)
            ],
            [
                {"code": f"60000{i}", "name": f"Stock{i}", "current_price": 20.0}
                for i in range(4, 7)
            ],
        ]

        price_rows = []
        for idx, d in enumerate(dates):
            for i in range(1, 7):
                # Distinct gentle upward trends with small oscillation
                px = 20.0 * (1.0 + 0.0015 * idx + 0.005 * ((idx + i) % 3 - 1))
                price_rows.append(
                    {"market": "A", "code": f"60000{i}", "date": d, "close": px}
                )
        engine.upsert_named("daily_price", price_rows, ["market", "code", "date"])

        mock_cache = MagicMock()
        mock_cache.engine = engine
        with (
            patch("portfolio.target_optimizer.get_cache", return_value=mock_cache),
            patch(
                "portfolio.target_optimizer.DuckDBScreener",
                return_value=mock_screener,
            ),
        ):
            opt = TargetPortfolioOptimizer()
            res = opt.optimize(
                target_cagr=0.05,
                max_drawdown_limit=0.10,
                top_k=5,
                market="A",
                lookback_years=2,
                capital=500000.0,
            )

        assert res["success"] is True
        assert res["solver"] == "SLSQP"
        assert res["performance"]["out_of_sample"] is not None
        total_w = sum(h["target_weight"] for h in res["allocation"]["holdings"])
        cash_r = res["allocation"]["cash_reserve_ratio"]
        assert abs(total_w + cash_r - 1.0) < 0.02
        assert len(res["trade_tickets"]) > 0
        for t in res["trade_tickets"]:
            assert t["shares"] % 100 == 0

    def test_optimizer_train_window_universe_and_stamp_tax(self):
        import numpy as np

        opt = TargetPortfolioOptimizer()
        ret_mat = np.full((30, 2), 0.001)
        weights = np.array([0.5, 0.5])
        a_daily = opt._simulate_portfolio(ret_mat, weights, 0.0, market="A")
        fund_daily = opt._simulate_portfolio(ret_mat, weights, 0.0, market="FUND")
        assert len(a_daily) == 30
        assert opt._stamp_tax_for_market("A") > 0
        assert opt._stamp_tax_for_market("FUND") == 0.0
        assert len(fund_daily) == 30

        mock_engine = MagicMock()
        mock_engine.fetchall.return_value = [
            {"code": "600001", "name": "S1", "sector": "金融", "pool_score": 0.2},
            {"code": "600002", "name": "S2", "sector": "消费", "pool_score": 0.1},
        ]
        opt.cache = MagicMock(engine=mock_engine)
        cands = opt._select_train_window_universe(
            market="A",
            lookback_start="2023-01-01",
            train_cutoff="2025-01-01",
            candidate_pool_size=4,
        )
        assert set(cands.keys()) == {"600001", "600002"}
        query_params = mock_engine.fetchall.call_args[0][1]
        assert query_params[1] == "2023-01-01"
        assert query_params[2] == "2025-01-01"
