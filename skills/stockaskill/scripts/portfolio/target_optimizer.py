"""Goal-oriented portfolio optimizer using regularized SLSQP and risk budgeting.

Solves maximum-Sharpe portfolio weights via scipy SLSQP with covariance
shrinkage, evaluates in-sample and out-of-sample (70/30 split) metrics,
applies drawdown-budgeted cash scaling, and outputs board-lot trade tickets.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from advisor.screener_duckdb import DuckDBScreener
from cache import get_cache
from scipy.optimize import minimize

from portfolio.risk import RiskMetrics

logger = logging.getLogger(__name__)

_RF_ANNUAL = 0.025
_TRADING_DAYS = 252


class TargetPortfolioOptimizer:
    """Solve and validate target-constrained portfolios against historical data."""

    def __init__(self) -> None:
        self.cache = get_cache()
        self.screener = DuckDBScreener()

    @staticmethod
    def _solve_slsqp_max_sharpe(
        returns_mat: np.ndarray,
        rf_annual: float = _RF_ANNUAL,
    ) -> np.ndarray:
        """Solve maximum-Sharpe weights with regularized covariance via SLSQP."""
        n = returns_mat.shape[1]
        if n <= 1:
            return np.ones(n)

        mu_raw = np.mean(returns_mat, axis=0) * _TRADING_DAYS
        # James-Stein shrinkage toward cross-sectional mean
        mu = 0.7 * mu_raw + 0.3 * float(np.mean(mu_raw))
        cov_raw = np.cov(returns_mat, rowvar=False) * _TRADING_DAYS
        if cov_raw.ndim == 0:
            cov_raw = np.array([[float(cov_raw)]])
        # Diagonal shrinkage for numerical stability
        cov = cov_raw + 1e-4 * np.eye(n)

        min_w = min(0.05, 0.5 / n)
        max_w = max(min(0.40, 2.0 / n), 1.0 / n)
        bounds = [(min_w, max_w)] * n
        constraints = ({"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)},)
        w0 = np.ones(n) / float(n)

        def neg_sharpe(w: np.ndarray) -> float:
            port_ret = float(w @ mu)
            port_vol = float(np.sqrt(max(float(w @ cov @ w), 1e-10)))
            return -(port_ret - rf_annual) / port_vol

        res = minimize(
            neg_sharpe,
            w0,
            method="SLSQP",
            bounds=bounds,
            constraints=constraints,
            options={"maxiter": 200, "ftol": 1e-8},
        )
        if res.success and np.all(np.isfinite(res.x)) and np.sum(res.x) > 0:
            weights = np.maximum(res.x, 0.0)
            return weights / float(np.sum(weights))
        return w0

    @staticmethod
    def _eval_portfolio(
        port_daily: np.ndarray,
    ) -> Tuple[float, float, float, float, float]:
        """Compute (cagr, max_drawdown, sharpe, total_return, duration_years)."""
        if len(port_daily) == 0:
            return 0.0, 0.0, 0.0, 0.0, 0.0
        cum = np.cumprod(1.0 + port_daily)
        total_ret = float(cum[-1] - 1.0)
        duration_years = max(len(port_daily) / float(_TRADING_DAYS), 1.0 / 12.0)
        cagr = float(max(cum[-1], 1e-6) ** (1.0 / duration_years) - 1.0)
        mdd = float(abs(RiskMetrics(port_daily).max_drawdown()))
        sharpe = float(RiskMetrics(port_daily).sharpe_ratio())
        return cagr, mdd, sharpe, total_ret, duration_years

    def optimize(
        self,
        target_cagr: float = 0.08,
        max_drawdown_limit: float = 0.05,
        top_k: int = 5,
        market: str = "A",
        lookback_years: int = 3,
        candidate_pool_size: int = 12,
        allow_cash_buffer: bool = True,
        capital: float = 1_000_000.0,
    ) -> Dict[str, Any]:
        """Find optimal SLSQP portfolio weights matching risk/return targets.

        Args:
            target_cagr: Minimum required annualized compound return.
            max_drawdown_limit: Maximum allowed drawdown.
            top_k: Number of assets in the final portfolio.
            market: Market code (A, HK, US, FUND).
            lookback_years: Historical window in years.
            candidate_pool_size: Size of candidate pool to screen.
            allow_cash_buffer: Whether to scale equity via cash reserve.
            capital: Total capital for board-lot trade ticket sizing.

        Returns:
            Dict containing SLSQP allocation, in/out-of-sample metrics, and tickets.
        """
        half = max(2, candidate_pool_size // 2)
        mom_pool = self.screener.screen(
            market=market, preset="momentum_enhanced", top_n=half
        )
        vol_pool = self.screener.screen(market=market, preset="low_vol", top_n=half)

        candidates = {item["code"]: item for item in (mom_pool + vol_pool)}
        all_codes = list(candidates.keys())

        if len(all_codes) < top_k:
            return {
                "success": False,
                "message": f"Candidate pool size ({len(all_codes)}) < top_k ({top_k}).",
            }

        latest_mkt = self.screener._get_latest_market_date(market)
        anchor_dt = (
            datetime.strptime(latest_mkt, "%Y-%m-%d")
            if isinstance(latest_mkt, str) and latest_mkt
            else datetime.now()
        )
        lookback_start = (anchor_dt - timedelta(days=365 * lookback_years)).strftime(
            "%Y-%m-%d"
        )

        codes_ph = ",".join("?" for _ in all_codes)
        sql = f"""
        SELECT code, date, close
        FROM daily_price
        WHERE market = ? AND code IN ({codes_ph}) AND date >= ?
        ORDER BY date ASC
        """
        rows = self.cache.engine.fetchall(
            sql, tuple([market, *all_codes, lookback_start])
        )
        prices_by_date: Dict[str, Dict[str, float]] = {}
        for r in rows:
            close_val = float(r["close"])
            if close_val > 0:
                prices_by_date.setdefault(r["date"], {})[r["code"]] = close_val

        sorted_dates = sorted(prices_by_date.keys())
        if len(sorted_dates) < 60:
            return {
                "success": False,
                "message": "Insufficient historical data for optimization.",
            }

        # Filter out chronically gappy symbols instead of padding 0% returns
        min_coverage = int(0.80 * len(sorted_dates))
        coverage = {
            c: sum(1 for d in sorted_dates if c in prices_by_date[d]) for c in all_codes
        }
        eligible_codes = [c for c in all_codes if coverage[c] >= min_coverage]
        if len(eligible_codes) < top_k:
            eligible_codes = sorted(all_codes, key=lambda c: coverage[c], reverse=True)[
                : max(top_k, len(all_codes))
            ]

        # Rank eligible codes by individual Sharpe and pick top_k
        aligned_prices: Dict[str, List[float]] = {c: [] for c in eligible_codes}
        valid_date_indices: List[int] = []
        last_seen: Dict[str, float] = {}
        for idx, d in enumerate(sorted_dates):
            day_map = prices_by_date[d]
            for c in eligible_codes:
                if c in day_map:
                    last_seen[c] = day_map[c]
            if all(c in last_seen for c in eligible_codes):
                valid_date_indices.append(idx)
                for c in eligible_codes:
                    aligned_prices[c].append(last_seen[c])

        if len(valid_date_indices) < 40:
            return {
                "success": False,
                "message": "Insufficient overlapping trading dates across candidates.",
            }

        ret_cols: Dict[str, np.ndarray] = {}
        indiv_sharpe: Dict[str, float] = {}
        for c in eligible_codes:
            p_arr = np.array(aligned_prices[c], dtype=float)
            r_arr = np.diff(p_arr) / p_arr[:-1]
            ret_cols[c] = r_arr
            indiv_sharpe[c] = float(RiskMetrics(r_arr).sharpe_ratio())

        selected_codes = sorted(
            eligible_codes, key=lambda c: indiv_sharpe[c], reverse=True
        )[:top_k]
        mat = np.column_stack([ret_cols[c] for c in selected_codes])

        # Out-of-sample 70/30 walk-forward validation
        split_idx = max(20, int(len(mat) * 0.7))
        train_mat = mat[:split_idx]
        test_mat = mat[split_idx:]
        oos_weights = self._solve_slsqp_max_sharpe(train_mat)
        oos_metrics: Optional[Dict[str, float]] = None
        if len(test_mat) >= 10:
            oos_cagr, oos_mdd, oos_sharpe, _, _ = self._eval_portfolio(
                test_mat @ oos_weights
            )
            oos_metrics = {
                "cagr": round(oos_cagr, 4),
                "max_drawdown": round(oos_mdd, 4),
                "sharpe": round(oos_sharpe, 2),
                "days": int(len(test_mat)),
            }

        # Full-window SLSQP production weights
        eq_weights = self._solve_slsqp_max_sharpe(mat)
        asset_returns = mat @ eq_weights

        # Drawdown-budgeted cash scaling
        cash_ratio = 0.0
        if allow_cash_buffer:
            _, raw_mdd, _, _, _ = self._eval_portfolio(asset_returns)
            if raw_mdd > max_drawdown_limit and raw_mdd > 0:
                equity_scale = max(0.25, min(1.0, max_drawdown_limit / raw_mdd))
                equity_scale = round(equity_scale * 20.0) / 20.0
                cash_ratio = round(max(0.0, min(0.75, 1.0 - equity_scale)), 2)

        rf_daily = _RF_ANNUAL / float(_TRADING_DAYS)
        port_daily = (1.0 - cash_ratio) * asset_returns + (cash_ratio * rf_daily)
        cagr, mdd, sharpe, total_ret, duration_years = self._eval_portfolio(port_daily)
        is_met = cagr >= target_cagr and mdd <= max_drawdown_limit

        holdings = []
        trade_tickets = []
        lot_size = 100 if market == "A" else 1
        total_invested = 0.0

        for idx, code in enumerate(selected_codes):
            item = candidates.get(code, {})
            weight = round((1.0 - cash_ratio) * float(eq_weights[idx]), 4)
            latest_price = float(item.get("current_price", 0.0) or 0.0)
            holdings.append(
                {
                    "code": code,
                    "name": item.get("name", code),
                    "sector": item.get("sector", ""),
                    "target_weight": weight,
                    "latest_price": latest_price,
                }
            )
            if latest_price > 0 and capital > 0:
                target_amt = capital * weight
                shares = int(target_amt / latest_price / lot_size) * lot_size
                actual_amt = round(shares * latest_price, 2)
                total_invested += actual_amt
                if shares > 0:
                    trade_tickets.append(
                        {
                            "code": code,
                            "name": item.get("name", code),
                            "action": "BUY",
                            "shares": shares,
                            "price": round(latest_price, 2),
                            "amount": actual_amt,
                        }
                    )

        return {
            "success": True,
            "solver": "SLSQP",
            "target_criteria": {
                "target_cagr": target_cagr,
                "max_drawdown_limit": max_drawdown_limit,
                "top_k": top_k,
                "lookback_years": lookback_years,
                "capital": capital,
            },
            "performance": {
                "cagr": round(cagr, 4),
                "max_drawdown": round(mdd, 4),
                "sharpe": round(sharpe, 2),
                "total_return": round(total_ret, 4),
                "target_met": is_met,
                "backtest_years": round(duration_years, 1),
                "out_of_sample": oos_metrics,
            },
            "allocation": {
                "cash_reserve_ratio": cash_ratio,
                "holdings": holdings,
                "invested_capital": round(total_invested, 2),
                "cash_buffer_amount": round(max(0.0, capital - total_invested), 2),
            },
            "trade_tickets": trade_tickets,
            "summary_commentary": (
                f"SLSQP portfolio of {len(selected_codes)} assets achieves "
                f"CAGR {cagr * 100:.1f}% with Max Drawdown {mdd * 100:.1f}% "
                f"(Sharpe {sharpe:.2f}, Target met: "
                f"{'YES' if is_met else 'CLOSEST FRONTIER'})."
            ),
        }
