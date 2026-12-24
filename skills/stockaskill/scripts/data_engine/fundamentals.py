"""Core data engine: fundamentals module."""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from config import get as cfg_get
from utils import normalize_code_for_market

from data_engine.config import (
    _akshare_lock,
    _api_call,
    _cache,
    _is_rate_limit_or_disconnect,
    _report_no_data,
    _try_akshare,
    _try_yfinance,
    record_source_failure,
    record_source_success,
    source_available,
)
from data_engine.helpers import (
    _backfill_missing_factors,
    _backfill_valuation_from_price,
    infer_publish_date,
)
from data_engine.kline import _yfinance_symbol

logger = logging.getLogger(__name__)

_SOURCE_FUND_THS = "fundamentals_ths"
_SOURCE_FUND_SINA = "fundamentals_sina"
_SOURCE_FUND_HK = "fundamentals_hk"
_SOURCE_FUND_YF = "fundamentals_yf"


def _opt_float(val: Any, divisor: float = 1.0) -> Optional[float]:
    """Parse an optional numeric value, returning None when missing/NaN."""
    if val is None:
        return None
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned or cleaned in ("--", "-", "nan", "NaN", "None"):
            return None
        val = cleaned
    try:
        num = float(val)
    except (ValueError, TypeError):
        return None
    if num != num:  # NaN
        return None
    return num / divisor


def _availability_date(report_date: str) -> str:
    """Return a conservative public-availability date for a report period.

    Real publisher dates are not available from every upstream source. A
    configured lag prevents backtests from seeing a report before it could
    plausibly have been published.

    Args:
        report_date: Report period end as ``YYYY-MM-DD``.

    Returns:
        Availability date as ``YYYY-MM-DD``.
    """
    cleaned = str(report_date or "")[:10]
    try:
        base = datetime.strptime(cleaned, "%Y-%m-%d")
    except ValueError:
        base = datetime.now()
    lag = int(cfg_get("fundamental_publish_lag_days", 120))
    return (base + timedelta(days=lag)).strftime("%Y-%m-%d")


@_api_call("fundamentals_yf")
def _fetch_fundamentals_yfinance(
    code: str,
    market: str,
    yf,
) -> Optional[Dict[str, Any]]:
    """Fetch fundamentals from yfinance (HK/US markets)."""
    symbol = _yfinance_symbol(code, market)
    if market not in ("HK", "US"):
        return None
    try:
        ticker = yf.Ticker(symbol)
        info = ticker.info
        if not info:
            return None
        today = datetime.now().strftime("%Y-%m-%d")
        # Normalize yfinance scales to match AKShare expectations:
        # - dividendYield: 0-1 fraction (not percentage)
        # - roe/roa: decimal (0.15 = 15%)
        # - debtToEquity: raw ratio (1.5 = 1.5, not percentage)
        # - growth/margins: decimal
        _div_yield = _opt_float(info.get("dividendYield"))
        if _div_yield is not None and _div_yield > 1:
            _div_yield /= 100.0
        _debt = _opt_float(info.get("debtToEquity"))
        if _debt is not None and _debt > 10:
            _debt /= 100.0
        _roe = _opt_float(info.get("returnOnEquity"))
        if _roe is not None and _roe > 1:
            _roe /= 100.0
        _roa = _opt_float(info.get("returnOnAssets"))
        if _roa is not None and _roa > 1:
            _roa /= 100.0
        _pe_ttm = _opt_float(info.get("trailingPE"))
        _pe_fwd = _opt_float(info.get("forwardPE"))
        return {
            "code": code,
            "date": today,
            "publish_date": today,
            "market_cap": _opt_float(info.get("marketCap")),
            "pe_ttm": _pe_ttm,
            "pe_static": _pe_fwd if _pe_fwd is not None else _pe_ttm,
            "pb": _opt_float(info.get("priceToBook")),
            "ps_ttm": _opt_float(info.get("priceToSalesTrailing12Months")),
            "pcf_ttm": _opt_float(info.get("priceToCashflow")),
            "dividend_yield": _div_yield,
            "roe": _roe,
            "roa": _roa,
            "gross_margin": _opt_float(info.get("grossMargins")),
            "net_margin": _opt_float(info.get("profitMargins")),
            "revenue_growth": _opt_float(info.get("revenueGrowth")),
            "profit_growth": _opt_float(info.get("earningsGrowth")),
            "debt_ratio": _debt,
            "current_ratio": _opt_float(info.get("currentRatio")),
            "eps": _opt_float(info.get("trailingEps")),
            "bvps": _opt_float(info.get("bookValue")),
        }
    except Exception:
        return None


def get_fundamentals(
    code: str,
    market: str = "A",
    force_refresh: bool = False,
    cached_only: bool = False,
    max_age_days: int = 120,
) -> Optional[Dict[str, Any]]:
    """Get latest fundamental snapshot. Graceful degradation."""
    code = normalize_code_for_market(code, market)
    cached = _cache.get_latest_factor_snapshot(code, market=market)
    if cached_only:
        return cached
    if cached and not force_refresh:
        try:
            checked = _cache.kv_get_str(f"sync_checked:fundamentals:{market}:{code}")
            if isinstance(checked, str) and checked:
                return cached
        except Exception:
            pass
        # Add TTL check: if cached data is stale, refresh it.
        date_str = str(cached.get("publish_date") or cached.get("date") or "").strip()
        if date_str:
            try:
                snapshot_date = datetime.strptime(date_str, "%Y-%m-%d")
                if (datetime.now() - snapshot_date).days <= max_age_days:
                    return cached
            except ValueError:
                pass
    try:
        snapshot = _fetch_fundamentals(code, market)
        if snapshot:
            snapshot["market"] = market
            _backfill_missing_factors(snapshot, code, market)
            _cache.upsert_factor_snapshot([snapshot])
            try:
                ttl = int(cfg_get("cache_ttl.financial", 604800) or 604800)
                _cache.kv_set_str(
                    f"sync_checked:fundamentals:{market}:{code}",
                    datetime.now().strftime("%Y-%m-%d"),
                    ttl=ttl,
                )
            except Exception:
                pass
            return snapshot
    except RuntimeError as exc:
        msg = str(exc)
        if "Daily API limit reached" in msg:
            logger.debug("get_fundamentals API limit for %s, using cache", code)
        else:
            logger.warning("get_fundamentals fetch failed for %s: %s", code, exc)
    except Exception as exc:
        logger.warning("get_fundamentals fetch failed for %s: %s", code, exc)
    return cached


def _fetch_fundamentals_us_akshare(code: str, ak) -> Optional[Dict[str, Any]]:
    """Fetch US stock fundamentals via AKShare stock_financial_us_analysis_indicator_em.

    Returns a dict with the same schema as other fundamental fetchers.
    """
    try:
        with _akshare_lock:
            df = ak.stock_financial_us_analysis_indicator_em(symbol=code)
    except Exception:
        return None
    if df is None or df.empty:
        return None

    # Latest report row (AKShare returns newest first, row 0 = most recent)
    latest = df.iloc[0]
    today = datetime.now().strftime("%Y-%m-%d")

    def _get_num(col: str) -> Optional[float]:
        """Safely extract an optional numeric value from the AKShare DataFrame."""
        return _opt_float(latest.get(col))

    # EPS / BVPS (BPS not available, derive from equity ratio)
    eps = _get_num("BASIC_EPS")
    bvps: Optional[float] = None

    # PE/PB — compute from price if not directly available
    pe_ttm = _get_num("PE_TTM")
    pb = _get_num("PB")
    if (pe_ttm is None or pe_ttm <= 0) and eps is not None and eps > 0:
        # Fallback: compute PE from cached close price
        cached_rows = _cache.get_daily_price(code, market="US")
        if cached_rows:
            closes = [r.get("close", 0) for r in cached_rows if r.get("close", 0) > 0]
            if closes:
                pe_ttm = round(closes[0] / eps, 2)
    if (pb is None or pb <= 0) and bvps is not None and bvps > 0:
        cached_rows = _cache.get_daily_price(code, market="US")
        if cached_rows:
            closes = [r.get("close", 0) for r in cached_rows if r.get("close", 0) > 0]
            if closes:
                pb = round(closes[0] / bvps, 2)

    # Growth rates (AKShare returns percentage, convert to decimal)
    revenue_growth = _opt_float(latest.get("OPERATE_INCOME_YOY"), divisor=100.0)
    profit_growth = _opt_float(latest.get("PARENT_HOLDER_NETPROFIT_YOY"), divisor=100.0)

    # ROE/ROA (AKShare returns percentage, convert to decimal)
    roe = _opt_float(latest.get("ROE_AVG"), divisor=100.0)
    roa = _opt_float(latest.get("ROA"), divisor=100.0)

    # Margins (AKShare returns percentage, convert to decimal)
    gross_margin = _opt_float(latest.get("GROSS_PROFIT_RATIO"), divisor=100.0)
    net_margin = _opt_float(latest.get("NET_PROFIT_RATIO"), divisor=100.0)

    # Debt / liquidity (AKShare returns percentage for ratios)
    debt_ratio = _opt_float(latest.get("DEBT_ASSET_RATIO"), divisor=100.0)
    current_ratio = _get_num("CURRENT_RATIO")

    return {
        "code": code,
        "date": today,
        "market_cap": None,
        "pe_ttm": pe_ttm,
        "pe_static": pe_ttm,
        "pb": pb,
        "ps_ttm": None,
        "pcf_ttm": None,
        "dividend_yield": None,
        "roe": roe,
        "roa": roa,
        "gross_margin": gross_margin,
        "net_margin": net_margin,
        "revenue_growth": revenue_growth,
        "profit_growth": profit_growth,
        "debt_ratio": debt_ratio,
        "current_ratio": current_ratio,
        "eps": eps,
        "bvps": bvps,
    }


def _fetch_fundamentals(code: str, market: str) -> Optional[Dict[str, Any]]:
    """Fetch fundamentals from available source (THS -> Sina -> yfinance).

    For A-shares: THS provides detailed financials (ROE, margins, growth).
    PE/PB are computed from cached price + EPS/BVPS when available.
    For US/HK: yfinance is the primary source (AKShare US financials unreliable).
    """
    result: Optional[Dict[str, Any]] = None

    # US: AKShare first (yfinance often rate-limited)
    if market == "US":
        ak = _try_akshare()
        if ak is not None and source_available(_SOURCE_FUND_SINA):
            try:
                result = _fetch_fundamentals_us_akshare(code, ak)
                if result:
                    record_source_success(_SOURCE_FUND_SINA)
                    _backfill_valuation_from_price(result, code, market)
                    return result
            except Exception as exc:
                record_source_failure(
                    _SOURCE_FUND_SINA,
                    immediate=_is_rate_limit_or_disconnect(exc),
                )
        # Fallback: yfinance
        yf = _try_yfinance()
        if yf is not None and source_available(_SOURCE_FUND_YF):
            try:
                result = _fetch_fundamentals_yfinance(code, market, yf)
                if result:
                    record_source_success(_SOURCE_FUND_YF)
                    _backfill_valuation_from_price(result, code, market)
                    return result
            except Exception as exc:
                record_source_failure(
                    _SOURCE_FUND_YF,
                    immediate=_is_rate_limit_or_disconnect(exc),
                )

    # HK: yfinance first (AKShare US/HK financial endpoints are unreliable)
    if market == "HK":
        yf = _try_yfinance()
        if yf is not None and source_available(_SOURCE_FUND_YF):
            try:
                result = _fetch_fundamentals_yfinance(code, market, yf)
                if result:
                    record_source_success(_SOURCE_FUND_YF)
                    _backfill_valuation_from_price(result, code, market)
                    return result
            except Exception as exc:
                record_source_failure(
                    _SOURCE_FUND_YF,
                    immediate=_is_rate_limit_or_disconnect(exc),
                )
        ak = _try_akshare()
        if ak is not None and source_available(_SOURCE_FUND_HK):
            try:
                result = _fetch_fundamentals_hk_analysis(code, ak)
                if result:
                    record_source_success(_SOURCE_FUND_HK)
                    _backfill_valuation_from_price(result, code, market)
                    return result
            except Exception as exc:
                record_source_failure(
                    _SOURCE_FUND_HK,
                    immediate=_is_rate_limit_or_disconnect(exc),
                )

    # A-shares: THS first (only fall back to Sina if THS fails/unavailable)
    ak = _try_akshare()
    if ak is not None:
        ths_result: Optional[Dict[str, Any]] = None
        if source_available(_SOURCE_FUND_THS):
            try:
                ths_result = _fetch_fundamentals_ths(code, ak)
                if ths_result is not None:
                    record_source_success(_SOURCE_FUND_THS)
            except Exception as exc:
                record_source_failure(
                    _SOURCE_FUND_THS,
                    immediate=_is_rate_limit_or_disconnect(exc),
                )
        if ths_result is not None:
            result = ths_result
        elif source_available(_SOURCE_FUND_SINA):
            try:
                result = _fetch_fundamentals_ak(code, market, ak)
                if result is not None:
                    record_source_success(_SOURCE_FUND_SINA)
            except Exception as exc:
                record_source_failure(
                    _SOURCE_FUND_SINA,
                    immediate=_is_rate_limit_or_disconnect(exc),
                )
    if result:
        _backfill_valuation_from_price(result, code, market)
        return result
    _report_no_data(code, market, "fundamentals")
    return None


def _persist_financial_reports(rows: list[Dict[str, Any]], market: str) -> None:
    """Persist multi-period report snapshots into financial_report."""
    if not rows or not hasattr(_cache, "upsert_financial_report"):
        return
    report_rows: list[Dict[str, Any]] = []
    for row in rows:
        report_date = str(row.get("report_date") or row.get("date") or "").strip()[:10]
        if not report_date:
            continue
        item = dict(row)
        item["market"] = market
        item["report_date"] = report_date
        item["publish_date"] = infer_publish_date(report_date)
        report_rows.append(item)
    if report_rows:
        try:
            _cache.upsert_financial_report(report_rows)
        except Exception as exc:
            logger.debug("Failed to persist financial_report rows: %s", exc)


def _build_ths_snapshot(code: str, row: Any) -> Dict[str, Any]:
    """Build a single fundamental snapshot dict from one THS abstract row."""
    report_date = ""
    for candidate in ("报告期", "REPORT_DATE", "日期"):
        if candidate in row.index:
            report_date = str(row[candidate]).strip()[:10]
            break
    if not report_date:
        report_date = datetime.now().strftime("%Y-%m-%d")
    result: Dict[str, Any] = {
        "code": code,
        "date": report_date,
        "publish_date": infer_publish_date(report_date),
        "market_cap": None,
        "pe_ttm": None,
        "pe_static": None,
        "pb": None,
        "ps_ttm": None,
        "pcf_ttm": None,
        "dividend_yield": None,
        "roe": None,
        "roa": None,
        "gross_margin": None,
        "net_margin": None,
        "revenue_growth": None,
        "profit_growth": None,
        "debt_ratio": None,
        "current_ratio": None,
        "eps": None,
        "bvps": None,
    }
    _map_ths_field(row, "基本每股收益", result, "eps")
    _map_ths_field(row, "每股净资产", result, "bvps")
    _map_ths_field(row, "净资产收益率", result, "roe")
    _map_ths_field(row, "销售毛利率", result, "gross_margin")
    _map_ths_field(row, "销售净利率", result, "net_margin")
    _map_ths_field(row, "资产负债率", result, "debt_ratio")
    _map_ths_field(row, "营业总收入同比增长率", result, "revenue_growth")
    _map_ths_field(row, "净利润同比增长率", result, "profit_growth")
    _map_ths_field(row, "流动比率", result, "current_ratio")
    return result


@_api_call("fundamentals_ths")
def _fetch_fundamentals_ths(code: str, ak) -> Optional[Dict[str, Any]]:
    """Fetch A-share fundamentals via THS financial abstract (primary source).

    Extracts all reporting periods into ``financial_report`` for point-in-time
    backtesting and returns the latest period snapshot.
    """
    with _akshare_lock:
        df = ak.stock_financial_abstract_ths(symbol=code, indicator="按报告期")
    if df is None or df.empty:
        return None

    snapshots = [_build_ths_snapshot(code, df.iloc[idx]) for idx in range(len(df))]
    _persist_financial_reports(snapshots, "A")
    return snapshots[-1]


def _parse_chinese_number(text: Any) -> Optional[float]:
    """Convert a Chinese-formatted number string to float or None when missing.

    Handles formats like:
      "8827.11万" -> 88271100.0
      "29.57亿"   -> 2957000000.0
      "31.00%"    -> 0.31
      "0.1040"    -> 0.104
      "--"        -> None
    """
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text) if not (isinstance(text, float) and text != text) else None
    s = str(text).strip().replace(",", "").replace(" ", "")
    if not s or s in ("--", "-", ""):
        return None
    if s.endswith("%"):
        try:
            return float(s[:-1]) / 100.0
        except (ValueError, TypeError):
            return None
    multiplier = 1.0
    if s.endswith("亿"):
        multiplier = 1e8
        s = s[:-1]
    elif s.endswith("万"):
        multiplier = 1e4
        s = s[:-1]
    elif s.endswith("元"):
        s = s[:-1]
    try:
        return float(s) * multiplier
    except (ValueError, TypeError):
        return None


def _map_ths_field(row, col_name: str, target: dict, key: str) -> None:
    """Extract a field from a THS financial abstract row into a target dict."""
    if col_name not in row.index:
        return
    parsed = _parse_chinese_number(row[col_name])
    if parsed is not None:
        target[key] = parsed


@_api_call("fundamentals_hk")
def _fetch_fundamentals_hk_analysis(code: str, ak) -> Optional[Dict[str, Any]]:
    """Fetch HK fundamentals via stock_financial_hk_analysis_indicator_em.

    The older stock_financial_hk_report_em endpoint currently returns an HTML
    error page for most HK stocks; this function uses the working alternative.
    """
    with _akshare_lock:
        df = ak.stock_financial_hk_analysis_indicator_em(symbol=code)
    if df is None or df.empty:
        return None
    row = df.iloc[0]
    # Use REPORT_DATE if available, else today
    date_str = str(row.get("REPORT_DATE", ""))[:10]
    if not date_str:
        date_str = datetime.now().strftime("%Y-%m-%d")
    return {
        "code": code,
        "date": date_str,
        "publish_date": _availability_date(date_str),
        "market": "HK",
        "market_cap": None,  # backfilled from price/pool later
        "pe_ttm": None,
        "pe_static": None,
        "pb": None,
        "ps_ttm": None,
        "pcf_ttm": None,
        "dividend_yield": None,
        "roe": _opt_float(row.get("ROE_AVG"), divisor=100.0),
        "roa": _opt_float(row.get("ROA"), divisor=100.0),
        "gross_margin": _opt_float(row.get("GROSS_PROFIT_RATIO"), divisor=100.0),
        "net_margin": _opt_float(row.get("NET_PROFIT_RATIO"), divisor=100.0),
        "revenue_growth": _opt_float(row.get("OPERATE_INCOME_YOY"), divisor=100.0),
        "profit_growth": _opt_float(row.get("HOLDER_PROFIT_YOY"), divisor=100.0),
        "debt_ratio": _opt_float(row.get("DEBT_ASSET_RATIO"), divisor=100.0),
        "current_ratio": _opt_float(row.get("CURRENT_RATIO")),
        "eps": _opt_float(row.get("EPS_TTM")),
        "bvps": _opt_float(row.get("BPS")),
    }


@_api_call("fundamentals")
def _fetch_fundamentals_ak(code: str, market: str, ak) -> Optional[Dict[str, Any]]:
    """Fetch fundamentals via Sina financial abstract.

    Extracts ALL quarterly periods from the API response (not just the latest),
    enabling point-in-time historical backtesting.
    """
    result: Optional[Dict[str, Any]] = None
    with _akshare_lock:
        if market == "A":
            df = ak.stock_financial_report_sina(symbol=code, name="主要指标")
        elif market == "HK":
            result = _fetch_fundamentals_hk_analysis(code, ak)
            if result:
                return result
            # Fallback: try the old endpoint (may work for some stocks)
            df = ak.stock_financial_hk_report_em(symbol=code)
        elif market == "US":
            df = ak.stock_financial_us_report_em(symbol=code)
        else:
            return None
    if df is None or df.empty or len(df.columns) < 3:
        return None

    # Discover date columns (columns that look like dates)
    date_cols = []
    for col_idx in range(2, len(df.columns)):
        col_name = str(df.columns[col_idx])
        if len(col_name.replace("-", "")) >= 6:
            date_cols.append(col_name)

    if not date_cols:
        date_cols = [df.columns[2]]

    def _parse_one_period(df, col_name: str) -> Dict[str, Any]:
        """Build one fundamental snapshot from a single period column."""
        snap: Dict[str, Any] = {
            "code": code,
            "date": col_name,
            "publish_date": _availability_date(col_name),
            "market_cap": None,
            "pe_ttm": None,
            "pe_static": None,
            "pb": None,
            "ps_ttm": None,
            "pcf_ttm": None,
            "dividend_yield": None,
            "roe": None,
            "roa": None,
            "gross_margin": None,
            "net_margin": None,
            "revenue_growth": None,
            "profit_growth": None,
            "debt_ratio": None,
            "current_ratio": None,
            "eps": None,
            "bvps": None,
        }
        for i in range(len(df)):
            name = str(df.iloc[i, 1])
            val = df.iloc[i][col_name]
            v = _opt_float(val)
            if v is None:
                continue
            if name == "基本每股收益":
                snap["eps"] = v
            elif name == "每股净资产":
                snap["bvps"] = v
            elif name == "净资产收益率(ROE)":
                snap["roe"] = v / 100.0
            elif name == "毛利率":
                snap["gross_margin"] = v / 100.0
            elif name == "销售净利率":
                snap["net_margin"] = v / 100.0
            elif name == "资产负债率":
                snap["debt_ratio"] = v / 100.0
            elif name == "营业收入增长率":
                snap["revenue_growth"] = v / 100.0
            elif name == "归属母公司净利润增长率":
                snap["profit_growth"] = v / 100.0
            elif name == "流动比率":
                snap["current_ratio"] = v
        return snap

    # HK/US: return only latest (API structure differs)
    if market != "A":
        result = _parse_one_period(df, date_cols[0])
        result["market"] = market
        return result

    # A-shares: extract ALL periods for point-in-time history
    snapshots = []
    for dc in date_cols:
        snap = _parse_one_period(df, dc)
        snap["market"] = market
        snapshots.append(snap)

    if snapshots:
        _cache.upsert_factor_snapshot(snapshots)
        _persist_financial_reports(snapshots, market)
        # Return the latest for API compatibility
        return snapshots[0]
    return None
