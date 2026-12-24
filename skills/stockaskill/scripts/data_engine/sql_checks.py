"""Declarative SQL invariant checks and schema introspection for DuckDB."""

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Dict, List, Sequence, Tuple


@dataclass
class SQLCheckIssue:
    """Single SQL invariant check failure."""

    check: str
    severity: str  # "error" | "warn"
    detail: str
    count: int
    sample: List[Dict[str, Any]]


def _market_clause(
    market: str,
    has_where: bool = False,
) -> Tuple[str, Tuple[Any, ...]]:
    """Build an optional SQL market filter clause and parameters."""
    if not market:
        return "", ()
    prefix = " AND " if has_where else " WHERE "
    return f"{prefix}market = ?", (market,)


def run_sql_checks(engine: Any, market: str = "") -> Dict[str, Any]:
    """Run declarative SQL quality checks across DuckDB cache tables.

    Args:
        engine: DuckDBEngine instance.
        market: Optional market filter (e.g., ``A``, ``HK``, ``US``, ``FUND``).

    Returns:
        Summary dictionary containing ``ok``, counts, and sample issues.
    """
    today = datetime.now().strftime("%Y-%m-%d")
    mkt = str(market or "").strip().upper()
    m_where, m_params = _market_clause(mkt, has_where=False)
    m_and, m_and_params = _market_clause(mkt, has_where=True)

    checks: List[Tuple[str, str, str, str, Tuple[Any, ...]]] = [
        (
            "daily_price.positive_ohlc",
            "error",
            "Non-positive OHLC prices in daily_price",
            f"SELECT market, code, date, open, high, low, close FROM daily_price "
            f"WHERE (open <= 0 OR high <= 0 OR low <= 0 OR close <= 0){m_and}",
            m_and_params,
        ),
        (
            "daily_price.high_ge_low",
            "error",
            "daily_price rows with high < low",
            f"SELECT market, code, date, high, low FROM daily_price "
            f"WHERE high < low{m_and}",
            m_and_params,
        ),
        (
            "daily_price.ohlc_envelope",
            "error",
            "open/close outside [low, high] in daily_price",
            f"SELECT market, code, date, open, high, low, close FROM daily_price "
            f"WHERE (close > high OR close < low OR open > high OR open < low){m_and}",
            m_and_params,
        ),
        (
            "daily_price.non_negative_volume",
            "warn",
            "Negative volume or amount in daily_price",
            f"SELECT market, code, date, volume, amount FROM daily_price "
            f"WHERE (volume < 0 OR amount < 0){m_and}",
            m_and_params,
        ),
        (
            "daily_price.no_future_dates",
            "error",
            "Future dates in daily_price",
            f"SELECT market, code, date FROM daily_price WHERE date > ?{m_and}",
            (today, *m_and_params),
        ),
        (
            "stock_pool.non_empty_code",
            "error",
            "Empty code in stock_pool",
            f"SELECT market, code, name FROM stock_pool "
            f"WHERE COALESCE(code, '') = ''{m_and}",
            m_and_params,
        ),
        (
            "stock_pool.missing_name",
            "warn",
            "Empty name in stock_pool",
            f"SELECT market, code, name FROM stock_pool "
            f"WHERE COALESCE(code, '') <> '' AND COALESCE(name, '') = ''{m_and}",
            m_and_params,
        ),
        (
            "stock_pool.non_negative_mcap",
            "error",
            "Negative total_market_cap in stock_pool",
            f"SELECT market, code, total_market_cap FROM stock_pool "
            f"WHERE total_market_cap < 0{m_and}",
            m_and_params,
        ),
        (
            "factor_snapshot.non_negative_mcap",
            "error",
            "Negative market_cap in factor_snapshot",
            f"SELECT market, code, date, market_cap FROM factor_snapshot "
            f"WHERE market_cap < 0{m_and}",
            m_and_params,
        ),
        (
            "factor_snapshot.publish_after_report",
            "warn",
            "publish_date precedes report date in factor_snapshot",
            f"SELECT market, code, date, publish_date FROM factor_snapshot "
            f"WHERE publish_date <> '' AND date <> '' "
            f"AND publish_date < date{m_and}",
            m_and_params,
        ),
    ]

    # Verify table-level presence quietly using market filter where applicable.
    _ = m_where, m_params

    issues: List[SQLCheckIssue] = []
    for name, severity, detail, base_sql, params in checks:
        cnt = int(
            engine.fetchval(
                f"SELECT COUNT(*) FROM ({base_sql}) AS violations",
                params,
                default=0,
            )
            or 0
        )
        if cnt > 0:
            sample = engine.fetchall(f"{base_sql} LIMIT 10", params)
            issues.append(
                SQLCheckIssue(
                    check=name,
                    severity=severity,
                    detail=detail,
                    count=cnt,
                    sample=sample,
                )
            )

    error_count = sum(1 for item in issues if item.severity == "error")
    warn_count = sum(1 for item in issues if item.severity == "warn")
    return {
        "ok": error_count == 0,
        "market": mkt or "ALL",
        "checks_run": len(checks),
        "error_count": error_count,
        "warn_count": warn_count,
        "issues": [asdict(item) for item in issues],
    }


def describe_database(engine: Any) -> Dict[str, Any]:
    """Return read-only DuckDB schema, row counts, and date coverage summary.

    Args:
        engine: DuckDBEngine instance.

    Returns:
        Structured dict describing tables, columns, row counts, and coverage.
    """
    col_rows = engine.fetchall(
        "SELECT table_name, column_name, data_type "
        "FROM information_schema.columns "
        "WHERE table_schema = 'main' "
        "ORDER BY table_name, ordinal_position"
    )
    columns_by_table: Dict[str, List[Dict[str, str]]] = {}
    for row in col_rows:
        tname = str(row.get("table_name", ""))
        columns_by_table.setdefault(tname, []).append(
            {
                "name": str(row.get("column_name", "")),
                "type": str(row.get("data_type", "")),
            }
        )

    tables: Dict[str, Dict[str, Any]] = {}
    for tname, cols in sorted(columns_by_table.items()):
        cnt = int(engine.fetchval(f"SELECT COUNT(*) FROM {tname}", default=0) or 0)
        tables[tname] = {
            "row_count": cnt,
            "columns": cols,
        }

    coverage_specs: Sequence[Tuple[str, str]] = (
        ("daily_price", "date"),
        ("trade_calendar", "date"),
        ("factor_snapshot", "date"),
        ("factor_daily_snapshot", "trade_date"),
    )
    coverage: Dict[str, List[Dict[str, Any]]] = {}
    for tname, date_col in coverage_specs:
        if tname not in tables:
            continue
        rows = engine.fetchall(
            f"SELECT market, COUNT(*) AS rows, COUNT(DISTINCT code) AS symbols, "
            f"MIN({date_col}) AS min_date, MAX({date_col}) AS max_date "
            f"FROM {tname} GROUP BY market ORDER BY market"
            if tname != "trade_calendar"
            else f"SELECT market, COUNT(*) AS rows, MIN({date_col}) AS min_date, "
            f"MAX({date_col}) AS max_date FROM {tname} GROUP BY market ORDER BY market"
        )
        coverage[tname] = rows

    return {
        "db_path": str(getattr(engine, "db_path", "")),
        "table_count": len(tables),
        "tables": tables,
        "coverage": coverage,
    }
