"""Abstract base class for incremental cache-fetch patterns.

Eliminates duplicated "check cache â?compute fetch range â?fetch â?upsert â?fallback"
logic across get_kline, get_fund_nav, get_market_index, and get_fundamentals.
"""

import logging
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, cast

from config import get as cfg_get
from data_engine.config import _cold_start_date
from data_engine.helpers import _date_str, _latest_trading_day
from utils import normalize_code_for_market


def _safe_parse_date(s: str) -> Optional[datetime]:
    s = str(s).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _parse_date_or_now(value: str) -> datetime:
    """Parse a date string, falling back to the current time when malformed."""
    return _safe_parse_date(str(value)) or datetime.now()


def _latest_date(rows: List[Dict[str, Any]], field: str = "date") -> str:
    """Latest date string from cached rows (newest-first order assumed)."""
    if rows:
        return str(rows[0].get(field, "") or "").strip()
    return ""


def _earliest_date(rows: List[Dict[str, Any]], field: str = "date") -> str:
    """Earliest date string from cached rows."""
    values = sorted(
        str(r.get(field, "")).strip() for r in rows if str(r.get(field, "")).strip()
    )
    return values[0] if values else ""


def _as_date_str(value: Any) -> str:
    """Return a stripped date string only when *value* is a real str."""
    return value.strip() if isinstance(value, str) else ""


def _symbol_is_inactive(code: str, market: str) -> bool:
    """Return True when stock_pool explicitly marks *code* as inactive/delisted."""
    try:
        from cache import get_cache

        rows = get_cache().engine.fetchall(
            "SELECT is_active FROM stock_pool WHERE market=? AND code=? LIMIT 1",
            (market, code),
        )
        if rows:
            return not bool(rows[0].get("is_active", 1))
    except Exception:
        pass
    return False


class IncrementalCacheFetcher(ABC):
    """Base class that encodes the incremental cache-fetch lifecycle.

    Subclasses set ``code`` and ``market`` in their constructors.

    Subclass and override the abstract methods to wire in cache reads,
    cache writes, and the upstream fetch function.

    Lifecycle:
        1. read_cached() â?get existing rows from cache
        2. is_cache_fresh(cached) â?decide whether to skip API call
        3. compute_fetch_range(cached, days, full_history) â?(start, end)
        4. fetch(start, end) â?upstream fetch; return new rows or []
        5. write_cached(new_rows) â?upsert into cache
        6. read_cached() again â?return updated rows
        7. On fetch failure â?fall back to original cached rows
    """

    code: str = ""
    market: str = "A"

    @abstractmethod
    def read_cached(self) -> List[Dict[str, Any]]:
        """Read all cached rows for this data scope."""
        ...

    @abstractmethod
    def write_cached(self, rows: List[Dict[str, Any]]) -> None:
        """Upsert new rows into cache."""
        ...

    @abstractmethod
    def fetch(self, start: str, end: str) -> List[Dict[str, Any]]:
        """Fetch new data from upstream for [start, end]. Return empty on failure."""
        ...

    def _data_kind(self) -> str:
        """Return cache data-kind label for sync confirmation tracking."""
        return "data"

    def _entity_code(self) -> str:
        """Return the identifier used in sync-confirmation keys."""
        return getattr(self, "code", "") or getattr(self, "index_code", "")

    def _sync_checked_key(self) -> str:
        return (
            f"sync_checked:{self._data_kind()}:{self._market()}:{self._entity_code()}"
        )

    def _early_checked_key(self) -> str:
        return f"sync_early:{self._data_kind()}:{self._market()}:{self._entity_code()}"

    def _is_checked_through(self, target_date: str) -> bool:
        """Return True if *target_date* was recently confirmed via upstream."""
        if not target_date:
            return False
        try:
            from cache import get_cache

            checked = _as_date_str(get_cache().kv_get_str(self._sync_checked_key()))
            return bool(checked and checked >= target_date)
        except Exception:
            return False

    def _mark_checked_through(self, target_date: str) -> None:
        """Record that upstream was checked through *target_date*."""
        if not target_date:
            return
        try:
            from cache import get_cache

            cooldown = int(cfg_get("sync_no_new_data_cooldown_seconds", 21600) or 21600)
            get_cache().kv_set_str(self._sync_checked_key(), target_date, ttl=cooldown)
        except Exception:
            pass

    def _is_early_checked(self, target_start: str) -> bool:
        """Return True if upstream confirmed no older bars before *target_start*."""
        if not target_start:
            return False
        try:
            from cache import get_cache

            checked_start = _as_date_str(
                get_cache().kv_get_str(self._early_checked_key())
            )
            return bool(checked_start and checked_start <= target_start)
        except Exception:
            return False

    def _mark_early_checked(self, target_start: str) -> None:
        """Persist that no bars exist before the cached earliest date."""
        if not target_start:
            return
        try:
            from cache import get_cache

            ttl = int(
                cfg_get("sync_early_checked_ttl_seconds", 86400 * 30) or 86400 * 30
            )
            get_cache().kv_set_str(self._early_checked_key(), target_start, ttl=ttl)
        except Exception:
            pass

    def _listing_start(self, baseline: str) -> str:
        """Return the later of the market baseline and cached listing date."""
        try:
            from cache import get_cache

            cache = get_cache()
            rows = cache.engine.fetchall(
                "SELECT list_date FROM stock_pool WHERE market=? AND code=? LIMIT 1",
                (self._market(), self.code),
            )
            if rows:
                list_date = str(rows[0].get("list_date", "") or "")[:10]
                if list_date > baseline:
                    return list_date
        except Exception:  # pragma: no cover - metadata is best-effort
            pass
        return baseline

    def _trading_cutoff(self, days: int) -> str:
        """Return a cutoff representing *days* exchange sessions."""
        try:
            from cache import get_cache

            cutoff = get_cache()._trading_day_cutoff(days, market=self._market())
            if isinstance(cutoff, str) and cutoff:
                return cutoff
        except Exception:  # pragma: no cover - cache is normally available
            pass
        factor = float(cfg_get("trading_day_window_factor", 1.5))
        padding = int(cfg_get("trading_day_window_padding", 15))
        span = int(days * factor) + padding
        return (datetime.now() - timedelta(days=span)).strftime("%Y-%m-%d")

    def is_cache_fresh(
        self,
        cached: List[Dict[str, Any]],
        days: int,
        force_refresh: bool,
        full_history: bool = False,
    ) -> bool:
        """Return True if cache is sufficient and can skip the API call."""
        if not cached or force_refresh:
            return False
        latest = _latest_date(cached)
        if not latest:
            return False
        latest_dt = _safe_parse_date(latest)
        if latest_dt is None:
            return False
        today_str = _latest_trading_day(self._market()) or _date_str(datetime.now())
        tail_fresh = (_date_str(latest_dt) >= today_str) or self._is_checked_through(
            today_str
        )
        if not tail_fresh:
            return False
        if len(cached) >= days:
            return True
        earliest = _earliest_date(cached)
        cutoff = self._trading_cutoff(days)
        return bool(earliest and earliest <= cutoff) or self._is_early_checked(cutoff)

    def compute_fetch_range(
        self,
        cached: List[Dict[str, Any]],
        days: int,
        full_history: bool,
    ) -> tuple:
        """Return (start_date_str, end_date_str) for the upstream fetch.

        Default implementation handles the common incremental pattern:
        - full_history: pull from cold start or fill gaps
        - incremental: from latest cached date (+ padding) to today
        - cold start: from N days ago to today
        """
        today_str = _latest_trading_day(self._market()) or _date_str(datetime.now())
        padding = cfg_get("kline_incremental_padding_days", 3)

        if full_history:
            return self._full_history_range(cached, padding, today_str)

        if cached:
            latest = _latest_date(cached)
            if latest:
                latest_dt = _safe_parse_date(latest)
                if latest_dt:
                    start = _date_str(latest_dt - timedelta(days=padding))
                else:
                    start = self._trading_cutoff(days)
            else:
                start = self._trading_cutoff(days)
        else:
            start = self._trading_cutoff(days)

        return start, today_str

    def _full_history_range(
        self,
        cached: List[Dict[str, Any]],
        padding: int,
        today_str: str,
    ) -> tuple:
        """Compute fetch range for full_history mode.

        When both early and late gaps exist, fills early gap first (needed
        for backtest correctness), then late gap on the next run.
        """
        target_start = _cold_start_date(self._market())
        # Normalize to YYYY-MM-DD for consistent comparison with DB dates.
        if len(target_start) == 8 and target_start.isdigit():
            target_start = f"{target_start[:4]}-{target_start[4:6]}-{target_start[6:8]}"
        # Allow 14-day padding for cold start to account for weekends/holidays
        # at the beginning of the cold start year.
        _cold_start_end = _date_str(
            _parse_date_or_now(target_start) + timedelta(days=14)
        )

        if not cached:
            return target_start, today_str

        local_earliest = _earliest_date(cached)
        local_latest = _latest_date(cached)

        # Already fully covered â?nothing to fetch
        if (
            local_earliest
            and local_latest
            and local_earliest <= _cold_start_end
            and local_latest == today_str
        ):
            return None, None  # signals caller to skip fetch

        needs_early = local_earliest > _cold_start_end if local_earliest else True
        needs_latest = local_latest < today_str if local_latest else True

        if needs_early and needs_latest:
            early_dt = _safe_parse_date(local_earliest)
            latest_dt = _safe_parse_date(local_latest)
            if early_dt and latest_dt:
                # Check for middle gaps before committing to incremental fill.
                # If significant gaps exist, fetch full range to backfill.
                return target_start, _date_str(early_dt + timedelta(days=3))
            return target_start, _date_str(
                _parse_date_or_now(local_earliest) + timedelta(days=3)
            )
        elif needs_early:
            early_dt = _safe_parse_date(local_earliest)
            if early_dt:
                return target_start, _date_str(early_dt + timedelta(days=3))
            return target_start, today_str
        else:
            # needs_latest only
            latest_dt = _safe_parse_date(local_latest)
            if latest_dt:
                return _date_str(latest_dt - timedelta(days=padding)), today_str
            return _date_str(datetime.now() - timedelta(days=365 + 30)), today_str

    def run(
        self,
        days: int = 365,
        force_refresh: bool = False,
        full_history: bool = False,
        cached_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """Execute the full incremental fetch lifecycle.

        Returns cached rows (sliced to ``days``) after attempting to
        fill any gaps from the upstream source.
        """
        self._last_fetch_called = False
        self._last_fetch_failed = False
        cached = self.read_cached()

        if cached_only:
            return cached[:days] if cached else []

        if self.is_cache_fresh(cached, days, force_refresh, full_history):
            return cached[:days]

        start, end = self.compute_fetch_range(cached, days, full_history)

        if start is None and end is None:
            # Full history already covered â?skip fetch
            return cached[:days] if days else cached

        self._last_fetch_called = True
        try:
            new_rows = self.fetch(start, end)
        except Exception:
            self._last_fetch_failed = True
            return cached[:days] if cached else []

        today_str = _latest_trading_day(self._market()) or _date_str(datetime.now())
        if new_rows:
            self.write_cached(new_rows)
            if not self._last_fetch_failed and end and end >= today_str:
                self._mark_checked_through(today_str)
            cached = self.read_cached()
        else:
            if not self._last_fetch_failed and cached and end and end >= today_str:
                self._mark_checked_through(today_str)
            if not cached:
                cached = self.read_cached()

        if not self._last_fetch_failed and start and end and end < today_str:
            early_window_end = _date_str(_parse_date_or_now(start) + timedelta(days=14))
            earliest_after = _earliest_date(cached)
            if not new_rows or (earliest_after and earliest_after > early_window_end):
                self._mark_early_checked(start)

        return cached[:days] if cached else []

    def _market(self) -> str:
        """Return the market string for cold-start lookup. Override in subclass."""
        return "A"


# ---------------------------------------------------------------------------
# K-line fetcher
# ---------------------------------------------------------------------------


class KlineFetcher(IncrementalCacheFetcher):
    """Incremental fetcher for daily K-line (OHLCV) data."""

    def __init__(self, code: str, market: str = "A") -> None:
        self.code = normalize_code_for_market(code, market)
        self.market = market
        self._detect_quality = None
        self._fetch_fn = None

    def read_cached(self) -> List[Dict[str, Any]]:
        from cache import get_cache

        return get_cache().get_daily_price(self.code, market=self.market)

    def write_cached(self, rows: List[Dict[str, Any]]) -> None:
        from cache import get_cache
        from data_engine.helpers import detect_qfq_rebase_needed

        cache = get_cache()
        row_dates = [str(r.get("date", "")).strip()[:10] for r in rows if r.get("date")]
        min_new = min(row_dates) if row_dates else ""
        max_new = max(row_dates) if row_dates else ""
        rebase_start = detect_qfq_rebase_needed(cache, self.code, self.market, rows)
        if rebase_start and min_new and rebase_start < min_new:
            rebased = self.fetch(rebase_start, max_new)
            if rebased:
                logging.getLogger(__name__).info(
                    "Detected qfq adjustment drift for %s (%s); rebased from %s",
                    self.code,
                    self.market,
                    rebase_start,
                )
                rows = rebased
        if self._detect_quality:
            rows = self._detect_quality(rows, self.market)
        cache.upsert_daily_price(rows)

    def _data_kind(self) -> str:
        return "history"

    def fetch(self, start: str, end: str) -> List[Dict[str, Any]]:
        """Import the existing _fetch_kline from data_engine."""
        from data_engine import _fetch_kline
        from data_engine import kline as kline_mod

        rows = _fetch_kline(self.code, self.market, start, end)
        if not rows and getattr(kline_mod, "last_kline_fetch_failed", lambda: False)():
            self._last_fetch_failed = True
        return rows

    def _market(self) -> str:
        return self.market

    def is_cache_fresh(
        self,
        cached: List[Dict[str, Any]],
        days: int,
        force_refresh: bool,
        full_history: bool = False,
    ) -> bool:
        """Check freshness using DB-level query instead of loading all rows.

        Avoids false misses from non-trading suspensions, newly listed symbols
        with fewer than *days* sessions, or inactive/delisted symbols.
        """
        if force_refresh:
            return False
        from cache import get_cache

        cache = get_cache()
        latest = _as_date_str(cache.get_latest_date(self.code, market=self.market))
        if not latest:
            return False

        today_str = _latest_trading_day(self._market()) or _date_str(datetime.now())
        tail_fresh = (
            latest >= today_str
            or self._is_checked_through(today_str)
            or _symbol_is_inactive(self.code, self.market)
        )
        if not tail_fresh:
            return False

        earliest = _as_date_str(cache.get_earliest_date(self.code, market=self.market))
        if not full_history:
            if len(cached) >= days:
                return True
            cutoff = self._trading_cutoff(days)
            effective_cutoff = self._listing_start(cutoff)
            effective_end = _date_str(
                _parse_date_or_now(effective_cutoff) + timedelta(days=14)
            )
            return bool(earliest and earliest <= effective_end) or (
                self._is_early_checked(effective_cutoff)
            )

        target_start = _cold_start_date(self._market())
        if len(target_start) == 8 and target_start.isdigit():
            target_start = f"{target_start[:4]}-{target_start[4:6]}-{target_start[6:8]}"
        effective_start = self._listing_start(target_start)
        effective_end = _date_str(
            _parse_date_or_now(effective_start) + timedelta(days=14)
        )
        return bool(earliest and earliest <= effective_end) or self._is_early_checked(
            effective_start
        )

    def compute_fetch_range(
        self,
        cached: List[Dict[str, Any]],
        days: int,
        full_history: bool,
    ) -> tuple:
        """Compute fetch range using DB-level MIN/MAX queries."""
        today_str = _latest_trading_day(self._market()) or _date_str(datetime.now())
        padding = cfg_get("kline_incremental_padding_days", 3)

        if full_history:
            return self._full_history_range(cached, padding, today_str)

        from cache import get_cache

        cache = get_cache()
        latest = _as_date_str(cache.get_latest_date(self.code, market=self.market))
        earliest = _as_date_str(cache.get_earliest_date(self.code, market=self.market))

        if latest:
            tail_fresh = (
                latest >= today_str
                or self._is_checked_through(today_str)
                or _symbol_is_inactive(self.code, self.market)
            )
            if tail_fresh and len(cached) < days and earliest:
                cutoff = self._trading_cutoff(days)
                effective_cutoff = self._listing_start(cutoff)
                early_dt = _safe_parse_date(earliest)
                if early_dt:
                    return effective_cutoff, _date_str(early_dt + timedelta(days=3))
            latest_dt = _safe_parse_date(latest)
            if latest_dt:
                start = _date_str(latest_dt - timedelta(days=padding))
            else:
                start = self._trading_cutoff(days)
        else:
            start = self._trading_cutoff(days)

        return start, today_str

    def _full_history_range(
        self,
        cached: List[Dict[str, Any]],
        padding: int,
        today_str: str,
    ) -> tuple:
        """Compute full-history range using DB-level MIN/MAX without full re-pulls."""
        target_start = _cold_start_date(self._market())
        if len(target_start) == 8 and target_start.isdigit():
            target_start = f"{target_start[:4]}-{target_start[4:6]}-{target_start[6:8]}"
        target_start = self._listing_start(target_start)
        _cold_start_end = _date_str(
            _parse_date_or_now(target_start) + timedelta(days=14)
        )

        if not cached:
            return target_start, today_str

        from cache import get_cache

        cache = get_cache()
        local_earliest = _as_date_str(
            cache.get_earliest_date(self.code, market=self.market)
        )
        local_latest = _as_date_str(
            cache.get_latest_date(self.code, market=self.market)
        )

        # Already fully covered â?nothing to fetch
        early_fresh = bool(
            local_earliest and local_earliest <= _cold_start_end
        ) or self._is_early_checked(target_start)
        tail_fresh = bool(
            local_latest
            and (
                local_latest >= today_str
                or self._is_checked_through(today_str)
                or _symbol_is_inactive(self.code, self.market)
            )
        )
        if early_fresh and tail_fresh:
            return None, None

        if not early_fresh:
            early_dt = _safe_parse_date(local_earliest)
            if early_dt:
                return target_start, _date_str(early_dt + timedelta(days=3))
            return target_start, today_str

        latest_dt = _safe_parse_date(local_latest)
        if latest_dt:
            return _date_str(latest_dt - timedelta(days=padding)), today_str
        return _date_str(datetime.now() - timedelta(days=365 + 30)), today_str


def get_kline_incremental(
    code: str,
    market: str = "A",
    days: int = 365,
    force_refresh: bool = False,
    full_history: bool = False,
    cached_only: bool = False,
    detect_quality=None,
) -> List[Dict[str, Any]]:
    """Get K-line data via the incremental fetcher.

    This is the new entry point; the old get_kline in data_engine.py
    should be replaced by calls to this function.
    """
    fetcher = KlineFetcher(code, market)
    fetcher._detect_quality = detect_quality
    return fetcher.run(days, force_refresh, full_history, cached_only)


# ---------------------------------------------------------------------------
# Fund NAV fetcher
# ---------------------------------------------------------------------------


class FundNavFetcher(IncrementalCacheFetcher):
    """Incremental fetcher for ETF/fund NAV history."""

    def __init__(self, code: str, days: int = 365) -> None:
        self.code = code
        self._days = days

    def _data_kind(self) -> str:
        return "nav"

    def _market(self) -> str:
        return "FUND"

    def read_cached(self) -> List[Dict[str, Any]]:
        from cache import get_cache

        return get_cache().get_fund_nav(self.code, self._days)

    def write_cached(self, rows: List[Dict[str, Any]]) -> None:
        from cache import get_cache

        get_cache().upsert_fund_nav(rows)

    def fetch(self, start: str, end: str) -> List[Dict[str, Any]]:
        """Fetch ETF/fund NAV history via AKShare fund_etf_fund_info_em."""
        logger = logging.getLogger(__name__)
        from data_engine import _akshare_lock, _try_akshare, safe_float

        ak = _try_akshare()
        if not ak:
            return []

        try:
            with _akshare_lock:
                try:
                    df = ak.fund_etf_fund_info_em(
                        fund=self.code, start_date=start, end_date=end
                    )
                except TypeError:
                    df = ak.fund_etf_fund_info_em(fund=self.code)
            if df is None or df.empty:
                return []

            # AKShare returns Chinese column names; keep a positional fallback.
            col_map = {}
            for col in df.columns:
                name = str(col)
                if "净值日期" in name or "date" in name.lower():
                    col_map[col] = "date"
                elif "单位净值" in name or "unit" in name.lower():
                    col_map[col] = "nav"
                elif "累计净值" in name or "accum" in name.lower():
                    col_map[col] = "acc_nav"
            if "date" not in col_map.values():
                ordered = list(df.columns)
                if len(ordered) >= 3:
                    col_map = {
                        ordered[0]: "date",
                        ordered[1]: "nav",
                        ordered[2]: "acc_nav",
                    }
            df = df.rename(columns=col_map)

            if "date" not in df.columns:
                return []

            df["date"] = df["date"].astype(str).str.replace("-", "")
            clean_start = start.replace("-", "")
            clean_end = end.replace("-", "")
            mask = (df["date"] >= clean_start) & (df["date"] <= clean_end)
            df = df[mask]

            rows = []
            for _, r in df.iterrows():
                raw_date = str(r.get("date", ""))
                # Normalize to YYYY-MM-DD for system-wide consistency
                raw_clean = raw_date.replace("-", "")
                if len(raw_clean) >= 8 and raw_clean[:8].isdigit():
                    norm_date = f"{raw_clean[:4]}-{raw_clean[4:6]}-{raw_clean[6:8]}"
                else:
                    norm_date = raw_date
                rows.append(
                    {
                        "code": self.code,
                        "date": norm_date,
                        "nav": safe_float(r.get("nav", 0)),
                        "acc_nav": safe_float(r.get("acc_nav", 0)),
                    }
                )
            return rows
        except Exception as exc:
            logger.warning("FundNavFetcher fetch failed for %s: %s", self.code, exc)
        return []


def get_fund_nav_incremental(
    code: str,
    days: int = 365,
    cached_only: bool = False,
    force_refresh: bool = False,
    full_history: bool = False,
) -> List[Dict[str, Any]]:
    """Get ETF NAV history via the incremental fetcher."""
    fetcher = FundNavFetcher(code, days)
    return fetcher.run(days, force_refresh, full_history, cached_only)


# ---------------------------------------------------------------------------
# Market index fetcher
# ---------------------------------------------------------------------------


class MarketIndexFetcher(IncrementalCacheFetcher):
    """Incremental fetcher for market index K-line data."""

    def __init__(self, index_code: str, days: int = 250) -> None:
        self.index_code = index_code
        self._days = days

    def _data_kind(self) -> str:
        return "index"

    def is_cache_fresh(
        self,
        cached: List[Dict[str, Any]],
        days: int,
        force_refresh: bool,
        full_history: bool = False,
    ) -> bool:
        """Check index freshness via latest date without re-pulling short indices."""
        if force_refresh or not cached:
            return False
        from cache import get_cache

        latest = _as_date_str(get_cache().get_latest_market_index_date(self.index_code))
        if not latest:
            latest = _latest_date(cached)
        if not latest:
            return False
        today_str = _latest_trading_day(self._market()) or _date_str(datetime.now())
        tail_fresh = (latest >= today_str) or self._is_checked_through(today_str)
        if not tail_fresh:
            return False
        if len(cached) >= days:
            return True
        cutoff = self._trading_cutoff(days)
        earliest = _earliest_date(cached)
        return bool(earliest and earliest <= cutoff) or self._is_early_checked(cutoff)

    def read_cached(self) -> List[Dict[str, Any]]:
        from cache import get_cache

        return get_cache().get_market_index(self.index_code, self._days)

    def write_cached(self, rows: List[Dict[str, Any]]) -> None:
        from cache import get_cache

        get_cache().upsert_market_index(rows)

    def fetch(self, start: str, end: str) -> List[Dict[str, Any]]:
        """Import the existing _fetch_market_index from data_engine."""
        from data_engine import _fetch_market_index

        return cast(
            List[Dict[str, Any]],
            _fetch_market_index(self.index_code, start, end),
        )


def get_market_index_incremental(
    index_code: str = "000001",
    days: int = 250,
    cached_only: bool = False,
    force_refresh: bool = False,
) -> List[Dict[str, Any]]:
    """Get market index K-line via the incremental fetcher."""
    fetcher = MarketIndexFetcher(index_code, days)
    return fetcher.run(days, force_refresh, full_history=False, cached_only=cached_only)
