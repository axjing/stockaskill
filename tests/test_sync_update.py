"""Tests for data_engine.sync_update dynamic incremental synchronization."""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from data_engine.sync_update import (
    compute_incremental_fetch_window,
    get_market_watermark,
    get_scope_watermark,
    get_symbol_watermark,
    update_symbol_incremental,
    update_symbols_batch,
    validate_ohlc_record,
)


class TestValidateOHLCRecord:
    """Tests for validate_ohlc_record data validation logic."""

    def test_valid_record(self):
        row = {
            "date": "2026-05-10",
            "open": 10.0,
            "high": 12.0,
            "low": 9.5,
            "close": 11.0,
            "volume": 100000,
        }
        assert validate_ohlc_record(row) is True

    def test_reject_negative_price(self):
        row = {
            "date": "2026-05-10",
            "open": -10.0,
            "high": 12.0,
            "low": 9.5,
            "close": 11.0,
        }
        assert validate_ohlc_record(row) is False

    def test_reject_zero_close(self):
        row = {
            "date": "2026-05-10",
            "open": 10.0,
            "high": 12.0,
            "low": 9.5,
            "close": 0.0,
        }
        assert validate_ohlc_record(row) is False

    def test_reject_inverted_high_low(self):
        row = {
            "date": "2026-05-10",
            "open": 10.0,
            "high": 8.0,
            "low": 12.0,
            "close": 9.0,
        }
        assert validate_ohlc_record(row) is False

    def test_reject_close_exceeding_high(self):
        row = {
            "date": "2026-05-10",
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 12.0,
        }
        assert validate_ohlc_record(row) is False

    def test_reject_future_date(self):
        future_date = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
        row = {
            "date": future_date,
            "open": 10.0,
            "high": 11.0,
            "low": 9.0,
            "close": 10.5,
        }
        assert validate_ohlc_record(row) is False


class TestComputeIncrementalFetchWindow:
    """Tests for compute_incremental_fetch_window range detection."""

    def test_cold_start_window(self):
        start, end = compute_incremental_fetch_window(None, market="A")
        assert start is not None
        assert end is not None
        assert start.startswith("2000-01-01")

    def test_already_fresh_skips_fetch(self):
        latest = "2026-12-31"
        start, end = compute_incremental_fetch_window(latest, market="A")
        assert start is None
        assert end is not None

    def test_stale_data_with_padding(self):
        last_date = "2026-06-15"
        start, end = compute_incremental_fetch_window(
            last_date, market="A", padding_days=3
        )
        assert start == "2026-06-12"
        assert end is not None


class TestWatermarks:
    """Tests for watermark reader functions."""

    @patch("data_engine.sync_update.get_cache")
    def test_symbol_watermark(self, mock_get_cache):
        mock_cache = MagicMock()
        mock_cache.get_latest_date.return_value = "2026-07-17"
        mock_get_cache.return_value = mock_cache

        watermark = get_symbol_watermark("600519", "A")
        assert watermark == "2026-07-17"
        mock_cache.get_latest_date.assert_called_with("600519", market="A")

    @patch("data_engine.sync_update.get_cache")
    def test_market_watermark(self, mock_get_cache):
        mock_cache = MagicMock()
        mock_cache.get_latest_daily_price_date.return_value = "2026-07-17"
        mock_get_cache.return_value = mock_cache

        watermark = get_market_watermark("A")
        assert watermark == "2026-07-17"
        mock_cache.get_latest_daily_price_date.assert_called_with(market="A")

    @patch("data_engine.sync_update.get_symbol_watermark")
    def test_scope_watermark(self, mock_sym_watermark):
        mock_sym_watermark.side_effect = lambda c, m: (
            "2026-10-30" if c == "600519" else "2026-10-25"
        )
        wm = get_scope_watermark(["600519", "000858"], market="A")
        assert wm == "2026-10-30"


class TestUpdateSymbolIncremental:
    """Tests for update_symbol_incremental flow."""

    @patch("data_engine.sync_update.get_symbol_watermark")
    @patch("data_engine.sync_update.compute_incremental_fetch_window")
    def test_up_to_date_short_circuit(self, mock_window, mock_watermark):
        mock_watermark.return_value = "2026-10-30"
        mock_window.return_value = (None, "2026-10-30")

        res = update_symbol_incremental("600519", "A")
        assert res["status"] == "up_to_date"
        assert res["fetched_rows"] == 0

    @patch("data_engine.sync_update.get_symbol_watermark")
    @patch("data_engine.sync_update.compute_incremental_fetch_window")
    @patch("data_engine.kline._fetch_kline")
    @patch("data_engine.sync_update.get_cache")
    def test_fetches_and_filters_bad_records(
        self, mock_get_cache, mock_fetch, mock_window, mock_watermark
    ):
        mock_watermark.side_effect = ["2026-07-15", "2026-07-18"]
        mock_window.return_value = ("2026-07-12", "2026-07-18")
        mock_cache = MagicMock()
        mock_get_cache.return_value = mock_cache

        mock_fetch.return_value = [
            {
                "date": "2026-07-16",
                "open": 100.0,
                "high": 105.0,
                "low": 98.0,
                "close": 102.0,
            },
            {
                "date": "2026-07-17",
                "open": -10.0,
                "high": 10.0,
                "low": 5.0,
                "close": 8.0,
            },  # Bad!
        ]

        res = update_symbol_incremental("600519", "A", trigger_snapshot=False)
        assert res["status"] == "updated"
        assert res["fetched_rows"] == 2
        assert res["validated_rows"] == 1
        assert res["rejected_rows"] == 1
        mock_cache.upsert_daily_price.assert_called_once()


class TestUpdateSymbolsBatch:
    """Tests for batch updating multiple symbols."""

    @patch("data_engine.sync_update.update_symbol_incremental")
    def test_batch_execution(self, mock_update):
        mock_update.side_effect = [
            {"status": "updated", "validated_rows": 5, "rejected_rows": 0},
            {"status": "up_to_date", "validated_rows": 0, "rejected_rows": 0},
        ]

        res = update_symbols_batch(
            ["600519", "000858"], market="A", trigger_snapshot=False
        )
        assert res["total_symbols"] == 2
        assert res["updated_symbols"] == 1
        assert res["already_up_to_date"] == 1
        assert res["total_ingested_rows"] == 5

    @patch("data_engine.sync_update.update_symbol_incremental")
    @patch("data_engine.helpers._upsert_scope_sync_state")
    @patch("data_engine.sync_update.get_scope_watermark")
    def test_batch_execution_with_scope(self, mock_wm, mock_scope_sync, mock_update):
        mock_update.return_value = {
            "status": "up_to_date",
            "validated_rows": 0,
            "rejected_rows": 0,
        }
        mock_wm.return_value = "2026-10-30"

        res = update_symbols_batch(
            ["600519"],
            market="A",
            trigger_snapshot=False,
            scope_type="watchlist",
            scope_key="A",
        )
        assert res["total_symbols"] == 1
        mock_scope_sync.assert_called_once_with(
            "watchlist", "A", "A", "summary", status="ok", covered_date="2026-10-30"
        )


class TestTradeCalendarSync:
    """Tests for trade calendar synchronization."""

    @patch("cache.get_cache")
    def test_sync_trade_calendar_mock(self, mock_get_cache):
        from data_engine.helpers import sync_trade_calendar

        with patch("akshare.tool_trade_date_hist_sina") as mock_sina:
            import pandas as pd

            mock_sina.return_value = pd.DataFrame(
                {"trade_date": ["2026-10-29", "2026-10-30"]}
            )
            count = sync_trade_calendar(market="A")
            assert count == 2
            mock_get_cache().upsert_trade_calendar.assert_called_once()

    def test_sync_trade_calendar_unsupported_market(self):
        from data_engine.helpers import sync_trade_calendar

        assert sync_trade_calendar(market="US") == 0

    def test_latest_trading_day_ignores_future_calendar_dates(self, tmp_path):
        from cache import CacheManager
        from data_engine.helpers import _latest_trading_day

        db = CacheManager(tmp_path / "cal.duckdb")
        past_day = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
        future_day = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
        db.upsert_trade_calendar(
            [
                {"market": "A", "date": past_day, "is_open": 1},
                {"market": "A", "date": future_day, "is_open": 1},
            ]
        )
        assert db.get_latest_trade_calendar_date("A") == past_day
        with patch("cache.get_cache", return_value=db):
            assert _latest_trading_day("A", auto_sync=False) == past_day


class TestIncrementalResilience:
    """Regression tests for avoiding redundant full/repeated fetches."""

    def test_full_history_with_suspension_gap_only_fetches_tail(self, tmp_path):
        from cache import CacheManager
        from incremental_fetcher import KlineFetcher

        db = CacheManager(tmp_path / "hist.duckdb")
        today = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        cal_days = [
            "2000-01-04",
            "2000-01-05",
            "2000-01-06",  # simulated suspension gap
            "2026-07-01",
            today,
        ]
        db.upsert_trade_calendar(
            [{"market": "A", "date": d, "is_open": 1} for d in cal_days]
        )
        # Seed 2000-01-04 .. 2026-07-01 (missing 2000-01-06 suspension & latest)
        rows = [
            {
                "market": "A",
                "code": "600519",
                "date": d,
                "open": 100.0,
                "high": 105.0,
                "low": 98.0,
                "close": 102.0,
                "volume": 1000.0,
                "amount": 102000.0,
            }
            for d in ("2000-01-04", "2000-01-05", "2026-07-01")
        ]
        db.upsert_daily_price(rows)
        db.upsert_stock_pool(
            [
                {
                    "market": "A",
                    "code": "600519",
                    "name": "Moutai",
                    "list_date": "2000-01-04",
                    "is_active": 1,
                }
            ]
        )

        with (
            patch("cache.get_cache", return_value=db),
            patch("data_engine.pool._cache", db),
            patch("incremental_fetcher._latest_trading_day", return_value=today),
        ):
            fetcher = KlineFetcher("600519", "A")
            start, end = fetcher.compute_fetch_range(
                db.get_daily_price("600519", market="A"),
                days=365,
                full_history=True,
            )
        assert start is not None
        assert start > "2026-06-01"
        assert end == today

    def test_new_listing_with_short_history_skips_api_when_fresh(self, tmp_path):
        from cache import CacheManager
        from incremental_fetcher import KlineFetcher

        db = CacheManager(tmp_path / "new.duckdb")
        today = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        list_date = (datetime.now() - timedelta(days=20)).strftime("%Y-%m-%d")
        db.upsert_stock_pool(
            [
                {
                    "market": "A",
                    "code": "603999",
                    "name": "NewCo",
                    "list_date": list_date,
                    "is_active": 1,
                }
            ]
        )
        rows = [
            {
                "market": "A",
                "code": "603999",
                "date": (datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d"),
                "open": 10.0,
                "high": 11.0,
                "low": 9.5,
                "close": 10.5,
                "volume": 1000.0,
                "amount": 10500.0,
            }
            for i in range(1, 15)
        ]
        db.upsert_daily_price(rows)

        with (
            patch("cache.get_cache", return_value=db),
            patch("data_engine.pool._cache", db),
            patch("incremental_fetcher._latest_trading_day", return_value=today),
        ):
            fetcher = KlineFetcher("603999", "A")
            cached = fetcher.read_cached()
            assert (
                fetcher.is_cache_fresh(
                    cached, days=365, force_refresh=False, full_history=False
                )
                is True
            )

    def test_suspended_stock_cooldown_skips_second_fetch(self, tmp_path):
        from cache import CacheManager

        db = CacheManager(tmp_path / "susp.duckdb")
        old_day = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
        target_day = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        db.upsert_daily_price(
            [
                {
                    "market": "A",
                    "code": "600001",
                    "date": old_day,
                    "open": 10.0,
                    "high": 10.5,
                    "low": 9.5,
                    "close": 10.0,
                    "volume": 1000.0,
                    "amount": 10000.0,
                }
            ]
        )

        with (
            patch("data_engine.sync_update.get_cache", return_value=db),
            patch(
                "data_engine.sync_update.compute_incremental_fetch_window",
                return_value=(old_day, target_day),
            ),
            patch("data_engine.kline._fetch_kline", return_value=[]) as mock_fetch,
            patch("data_engine.kline.last_kline_fetch_failed", return_value=False),
        ):
            first = update_symbol_incremental("600001", "A")
            second = update_symbol_incremental("600001", "A")

        assert first["status"] == "no_new_data"
        assert second["status"] == "up_to_date"
        mock_fetch.assert_called_once()


class TestQfqRebaseDriftGuard:
    """Tests for qfq corporate-action drift detection and automatic rebase."""

    def test_incremental_update_rebases_on_overlap_drift(self, tmp_path):
        from cache import CacheManager

        db = CacheManager(tmp_path / "rebase.duckdb")
        old_d1 = (datetime.now() - timedelta(days=20)).strftime("%Y-%m-%d")
        old_d2 = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
        new_d3 = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")

        # Cached pre-dividend prices (100.0)
        db.upsert_daily_price(
            [
                {
                    "market": "A",
                    "code": "600519",
                    "date": old_d1,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.0,
                    "volume": 1000.0,
                    "amount": 100000.0,
                },
                {
                    "market": "A",
                    "code": "600519",
                    "date": old_d2,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.0,
                    "volume": 1000.0,
                    "amount": 100000.0,
                },
            ]
        )

        # Incremental fetch overlaps old_d2 with post-dividend price (90.0 -> 10% drift)
        incremental_rows = [
            {
                "date": old_d2,
                "open": 90.0,
                "high": 91.0,
                "low": 89.0,
                "close": 90.0,
                "volume": 1000.0,
                "amount": 90000.0,
            },
            {
                "date": new_d3,
                "open": 91.0,
                "high": 92.0,
                "low": 90.0,
                "close": 91.5,
                "volume": 1200.0,
                "amount": 109800.0,
            },
        ]
        rebased_full_rows = [
            {
                "date": old_d1,
                "open": 90.0,
                "high": 91.0,
                "low": 89.0,
                "close": 90.0,
                "volume": 1000.0,
                "amount": 90000.0,
            },
            *incremental_rows,
        ]

        with (
            patch("data_engine.sync_update.get_cache", return_value=db),
            patch(
                "data_engine.sync_update.compute_incremental_fetch_window",
                return_value=(old_d2, new_d3),
            ),
            patch(
                "data_engine.kline._fetch_kline",
                side_effect=[incremental_rows, rebased_full_rows],
            ) as mock_fetch,
        ):
            res = update_symbol_incremental("600519", "A")

        assert res["status"] == "updated"
        assert res["rebased"] is True
        assert mock_fetch.call_count == 2
        assert mock_fetch.call_args_list[1].args == ("600519", "A", old_d1, new_d3)
        stored = {
            r["date"]: r["close"] for r in db.get_daily_price("600519", market="A")
        }
        assert stored[old_d1] == 90.0
        assert stored[old_d2] == 90.0
        assert stored[new_d3] == 91.5

    def test_kline_fetcher_rebases_on_overlap_drift(self, tmp_path):
        from cache import CacheManager
        from incremental_fetcher import KlineFetcher

        db = CacheManager(tmp_path / "fetcher_rebase.duckdb")
        old_d1 = (datetime.now() - timedelta(days=20)).strftime("%Y-%m-%d")
        old_d2 = (datetime.now() - timedelta(days=4)).strftime("%Y-%m-%d")
        new_d3 = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        db.upsert_daily_price(
            [
                {
                    "market": "A",
                    "code": "600519",
                    "date": old_d1,
                    "open": 50.0,
                    "high": 51.0,
                    "low": 49.0,
                    "close": 50.0,
                    "volume": 1000.0,
                    "amount": 50000.0,
                },
                {
                    "market": "A",
                    "code": "600519",
                    "date": old_d2,
                    "open": 50.0,
                    "high": 51.0,
                    "low": 49.0,
                    "close": 50.0,
                    "volume": 1000.0,
                    "amount": 50000.0,
                },
            ]
        )

        fetcher = KlineFetcher("600519", "A")
        drifted_tail = [
            {
                "market": "A",
                "code": "600519",
                "date": old_d2,
                "open": 45.0,
                "high": 46.0,
                "low": 44.0,
                "close": 45.0,
                "volume": 1000.0,
                "amount": 45000.0,
            },
            {
                "market": "A",
                "code": "600519",
                "date": new_d3,
                "open": 45.5,
                "high": 46.0,
                "low": 45.0,
                "close": 45.8,
                "volume": 1000.0,
                "amount": 45800.0,
            },
        ]
        full_rebased = [
            {
                "market": "A",
                "code": "600519",
                "date": old_d1,
                "open": 45.0,
                "high": 46.0,
                "low": 44.0,
                "close": 45.0,
                "volume": 1000.0,
                "amount": 45000.0,
            },
            *drifted_tail,
        ]
        with (
            patch("cache.get_cache", return_value=db),
            patch.object(fetcher, "fetch", return_value=full_rebased) as mock_fetch,
        ):
            fetcher.write_cached(drifted_tail)

        mock_fetch.assert_called_once_with(old_d1, new_d3)
        stored = {
            r["date"]: r["close"] for r in db.get_daily_price("600519", market="A")
        }
        assert stored[old_d1] == 45.0
