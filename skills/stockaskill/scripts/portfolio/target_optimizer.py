"""Goal-oriented portfolio optimizer with honest out-of-sample evaluation.

Assets and weights are selected on the TRAIN segment only, then frozen and
evaluated on the OOS segment. Reported returns include one-bar execution lag
and explicit transaction costs. Performance fields distinguish in-sample from
out-of-sample results; no figure is labelled "verified".

The screener is used only as a universe seed (and is latest-date based), so a
residual universe-selection look-ahead remains when ``codes`` are not supplied.
Passing explicit ``codes`` removes even that dependency.
"""

import logging
import math
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple, cast

import numpy as np
from advisor.screener_duckdb import DuckDBScreener
from cache import get_cache
from config import get as cfg_get
from scipy.optimize import minimize

from portfolio.position import lot_size_for_market
from portfolio.risk import RiskMetrics

logger = logging.getLogger(__name__)

_TRADING_DAYS = 252


class TargetPortfolioOptimizer:
    """Solve and validate target-constrained portfolios against historical data."""

    def __init__(self) -> None:
        self.cache = get_cache()
        self.screener = DuckDBScreener()
        self.risk_free = float(cfg_get("risk_free_rate", 0.025))
        self.cost_rate = float(cfg_get("transaction_cost.one_way", 0.0015))
        self.commission = float(cfg_get("commission", 0.0003))
        self.slippage = float(cfg_get("slippage", 0.001))
        self.stamp_tax = float(cfg_get("stamp_tax", 0.001))
        self.sector_cap = float(cfg_get("optimizer.sector_cap", 0.40))
        self.rebalance_every = int(cfg_get("optimizer.rebalance_every_days", 21))

    @staticmethod
    def _solve_slsqp_max_sharpe(
        returns_mat: np.ndarray,
        rf_annual: float = 0.025,
        sectors: Optional[List[str]] = None,
        sector_cap: Optional[float] = None,
    ) -> np.ndarray:
        """Solve maximum-Sharpe weights with shrinkage and a sector cap."""
        n = returns_mat.shape[1]
        if n <= 1:
            return np.ones(n)

        mu_raw = np.mean(returns_mat, axis=0) * _TRADING_DAYS
        mu = 0.7 * mu_raw + 0.3 * float(np.mean(mu_raw))
        cov_raw = np.cov(returns_mat, rowvar=False) * _TRADING_DAYS
        if cov_raw.ndim == 0:
            cov_raw = np.array([[float(cov_raw)]])
        cov = cov_raw + 1e-4 * np.eye(n)

        min_w = min(0.05, 0.5 / n)
        max_w = max(min(0.40, 2.0 / n), 1.0 / n)
        bounds = [(min_w, max_w)] * n
        constraints: List[Dict[str, Any]] = [
            {"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}
        ]
        if sectors and sector_cap is not None:
            labels = {label for label in set(sectors) if label}
            for label in sorted(labels):
                idx = [i for i, s in enumerate(sectors) if s == label]
                if 1 < len(idx) < n:
                    constraints.append(
                        {
                            "type": "ineq",
                            "fun": (
                                lambda w, idx=idx, cap=sector_cap: float(
                                    cap - np.sum(w[idx])
                                )
                            ),
                        }
                    )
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
            return cast(np.ndarray, weights / float(np.sum(weights)))
        return w0

    def _risk(self, returns: np.ndarray) -> RiskMetrics:
        """Build RiskMetrics with the same risk-free rate used by the solver."""
        return RiskMetrics(
            returns.tolist(),
            risk_free=self.risk_free,
            frequency=_TRADING_DAYS,
        )

    def _eval_portfolio(
        self,
        port_daily: np.ndarray,
    ) -> Tuple[float, float, float, float, float]:
        """Compute (cagr, max_drawdown, sharpe, total_return, duration_years)."""
        if len(port_daily) == 0:
            return 0.0, 0.0, 0.0, 0.0, 0.0
        cum = np.cumprod(1.0 + port_daily)
        total_ret = float(cum[-1] - 1.0)
        duration_years = max(len(port_daily) / float(_TRADING_DAYS), 1.0 / 12.0)
        cagr = float(max(cum[-1], 1e-6) ** (1.0 / duration_years) - 1.0)
        mdd = float(abs(self._risk(port_daily).max_drawdown()))
        sharpe = float(self._risk(port_daily).sharpe_ratio())
        return cagr, mdd, sharpe, total_ret, duration_years

    def _stamp_tax_for_market(self, market: str) -> float:
        """Return sell stamp tax (exempt for ETFs/US)."""
        return 0.0 if str(market).upper() in ("FUND", "US") else self.stamp_tax

    def _select_train_window_universe(
        self,
        market: str,
        lookback_start: str,
        train_cutoff: str,
        candidate_pool_size: int,
    ) -> Dict[str, Dict[str, Any]]:
        """Screen candidate universe using only prices on/before train_cutoff."""
        if not hasattr(self.cache, "engine") or not hasattr(
            self.cache.engine, "fetchall"
        ):
            return {}
        half = max(2, candidate_pool_size // 2)
        min_amount = float(cfg_get("min_avg_amount_20d", 20000000))
        sql = f"""
        WITH windowed AS (
            SELECT
                dp.code,
                dp.date,
                dp.close,
                dp.amount,
                AVG(dp.amount) OVER (
                    PARTITION BY dp.code ORDER BY dp.date
                    ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
                ) AS avg_amount_20d,
                LAG(dp.close, 60) OVER (
                    PARTITION BY dp.code ORDER BY dp.date
                ) AS close_60d,
                (dp.close - LAG(dp.close) OVER (
                    PARTITION BY dp.code ORDER BY dp.date
                )) / NULLIF(LAG(dp.close) OVER (
                    PARTITION BY dp.code ORDER BY dp.date
                ), 0) AS daily_ret,
                ROW_NUMBER() OVER (
                    PARTITION BY dp.code ORDER BY dp.date DESC
                ) AS rn
            FROM daily_price dp
            WHERE dp.market = ? AND dp.date >= ? AND dp.date <= ?
        ),
        stats AS (
            SELECT
                code,
                MAX(CASE WHEN rn = 1 THEN close ELSE 0 END) AS latest_close,
                MAX(CASE WHEN rn = 1 THEN close_60d ELSE 0 END) AS close_60d,
                MAX(CASE WHEN rn = 1 THEN avg_amount_20d ELSE 0 END) AS avg_amount_20d,
                STDDEV_POP(CASE WHEN rn <= 60 THEN daily_ret END) * SQRT(252)
                    AS ann_vol,
                COUNT(*) AS obs_days
            FROM windowed
            GROUP BY code
            HAVING COUNT(*) >= 60
        ),
        filtered AS (
            SELECT
                s.code,
                COALESCE(NULLIF(sp.name, ''), s.code) AS name,
                COALESCE(sp.sector, '') AS sector,
                CASE
                    WHEN s.close_60d > 0
                    THEN (s.latest_close - s.close_60d) / s.close_60d
                    ELSE 0.0
                END AS mom_60d,
                s.ann_vol
            FROM stats s
            LEFT JOIN stock_pool sp
                ON s.code = sp.code AND sp.market = ?
            WHERE s.latest_close > 2.0
              AND s.avg_amount_20d >= {min_amount:.2f}
              AND s.ann_vol > 0
              AND (sp.is_active IS NULL OR sp.is_active = 1)
              AND COALESCE(sp.name, '') NOT LIKE '%ST%'
              AND COALESCE(sp.name, '') NOT LIKE '%退%'
        ),
        mom_top AS (
            SELECT code, name, sector, mom_60d AS pool_score
            FROM filtered
            ORDER BY mom_60d DESC
            LIMIT ?
        ),
        vol_top AS (
            SELECT code, name, sector, (1.0 / ann_vol) AS pool_score
            FROM filtered
            ORDER BY ann_vol ASC
            LIMIT ?
        )
        SELECT * FROM mom_top
        UNION ALL
        SELECT * FROM vol_top
        """
        try:
            rows = self.cache.engine.fetchall(
                sql,
                (market, lookback_start, train_cutoff, market, half, half),
            )
        except Exception:
            return {}
        if not rows or not isinstance(rows[0], dict) or "pool_score" not in rows[0]:
            return {}
        candidates: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            code = str(row.get("code", "")).strip()
            if code and code not in candidates:
                candidates[code] = {
                    "code": code,
                    "name": str(row.get("name", code) or code),
                    "sector": str(row.get("sector", "") or ""),
                }
        return candidates

    @staticmethod
    def _select_diverse_top_k(
        eligible_codes: List[str],
        train_rets: Dict[str, np.ndarray],
        indiv_sharpe: Dict[str, float],
        top_k: int,
        max_corr: float = 0.85,
    ) -> List[str]:
        """Select top_k symbols ordered by train Sharpe while capping pairwise corr."""
        ranked = sorted(eligible_codes, key=lambda c: indiv_sharpe[c], reverse=True)
        selected: List[str] = []
        deferred: List[str] = []
        for code in ranked:
            if len(selected) >= top_k:
                break
            vec = train_rets[code]
            too_similar = False
            for chosen in selected:
                other = train_rets[chosen]
                if (
                    len(vec) >= 10
                    and len(vec) == len(other)
                    and float(np.std(vec)) > 0
                    and float(np.std(other)) > 0
                ):
                    corr = float(np.corrcoef(vec, other)[0, 1])
                    if corr >= max_corr:
                        too_similar = True
                        break
            if too_similar:
                deferred.append(code)
            else:
                selected.append(code)
        for code in deferred:
            if len(selected) >= top_k:
                break
            selected.append(code)
        return selected

    def _simulate_portfolio(
        self,
        ret_mat: np.ndarray,
        weights: np.ndarray,
        cash_ratio: float,
        market: str = "A",
    ) -> np.ndarray:
        """Lagged rebalance simulation with explicit buy/sell + stamp tax costs.

        Returns at bar ``t`` are earned by weights formed at bar ``t-1``.
        Positions are rebalanced to the frozen target every
        ``optimizer.rebalance_every_days`` bars, charging ``cost_rate`` on buys
        and ``cost_rate + sell_stamp_tax`` on sells.
        """
        if ret_mat.size == 0:
            return np.array([], dtype=float)
        invested = np.asarray(weights, dtype=float)
        total_w = float(invested.sum())
        if total_w <= 0:
            return np.zeros(len(ret_mat), dtype=float)
        invested = invested / total_w
        equity = 1.0 - cash_ratio
        target = invested * equity
        current = target.copy()
        cash = cash_ratio
        rf_daily = self.risk_free / float(_TRADING_DAYS)
        sell_rate = self.cost_rate + self._stamp_tax_for_market(market)
        round_trip_rate = self.cost_rate + sell_rate
        daily: List[float] = []

        for t in range(len(ret_mat)):
            gross = float(current @ ret_mat[t]) + cash * rf_daily
            daily.append(gross)
            current = current * (1.0 + ret_mat[t])
            cash *= 1.0 + rf_daily
            scale = float(current.sum() + cash)
            if scale > 0:
                current = current / scale
                cash = cash / scale
            if (t + 1) % max(1, self.rebalance_every) == 0:
                turnover = float(np.abs(current - target).sum()) / 2.0
                cost = turnover * round_trip_rate
                daily[-1] -= cost
                current = target * (1.0 - cost)
                cash = 1.0 - float(current.sum())

        return np.array(daily, dtype=float)

    def _latest_close(self, market: str, code: str) -> Tuple[float, str]:
        """Return the latest executed close and its date from daily_price."""
        rows = self.cache.engine.fetchall(
            "SELECT date, close FROM daily_price "
            "WHERE market=? AND code=? AND close>0 ORDER BY date DESC LIMIT 1",
            (market, code),
        )
        if not rows:
            return 0.0, ""
        return float(rows[0]["close"]), str(rows[0]["date"])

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
        codes: Optional[List[str]] = None,
        as_of_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Find optimal weights using train-only selection and OOS validation.

        Args:
            target_cagr: Minimum required annualized compound return.
            max_drawdown_limit: Maximum allowed drawdown.
            top_k: Number of assets in the final portfolio.
            market: Market code (A, HK, US, FUND).
            lookback_years: Historical window in years.
            candidate_pool_size: Screener universe size when codes is empty.
            allow_cash_buffer: Whether to scale equity via cash reserve.
            capital: Total capital for board-lot trade ticket sizing.
            codes: Explicit candidate pool; replaces screener-derived pool.
            as_of_date: Anchor date for the lookback window (defaults latest).

        Returns:
            Dict containing train-frozen allocation, in-sample and OOS
            cost-adjusted metrics, and board-lot trade tickets.
        """
        latest_mkt = as_of_date or self.screener._get_latest_market_date(market)
        anchor_dt = (
            datetime.strptime(latest_mkt, "%Y-%m-%d")
            if isinstance(latest_mkt, str) and latest_mkt
            else datetime.now()
        )
        lookback_start_dt = anchor_dt - timedelta(days=365 * lookback_years)
        lookback_start = lookback_start_dt.strftime("%Y-%m-%d")
        train_cutoff = (
            lookback_start_dt
            + timedelta(days=max(60, int(365 * lookback_years * 0.7)))
        ).strftime("%Y-%m-%d")

        if codes:
            candidates = {
                str(code).strip(): {
                    "code": str(code).strip(),
                    "name": str(code).strip(),
                    "sector": "",
                }
                for code in codes
                if str(code).strip()
            }
            universe_source = "explicit_codes"
            universe_lookahead_free = True
        else:
            candidates = self._select_train_window_universe(
                market=market,
                lookback_start=lookback_start,
                train_cutoff=train_cutoff,
                candidate_pool_size=candidate_pool_size,
            )
            if len(candidates) >= top_k:
                universe_source = "train_window_olap"
                universe_lookahead_free = True
            else:
                half = max(2, candidate_pool_size // 2)
                mom_pool = self.screener.screen(
                    market=market, preset="momentum_enhanced", top_n=half
                )
                vol_pool = self.screener.screen(
                    market=market, preset="low_vol", top_n=half
                )
                candidates = {
                    item["code"]: item for item in (mom_pool + vol_pool)
                }
                universe_source = "latest_screener_fallback"
                universe_lookahead_free = False

        all_codes = list(candidates.keys())
        if len(all_codes) < top_k:
            return {
                "success": False,
                "message": f"Candidate pool size ({len(all_codes)}) < top_k ({top_k}).",
            }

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
                prices_by_date.setdefault(str(r["date"]), {})[r["code"]] = close_val

        sorted_dates = sorted(prices_by_date.keys())
        if len(sorted_dates) < 60:
            return {
                "success": False,
                "message": "Insufficient historical data for optimization.",
            }

        min_coverage = int(0.80 * len(sorted_dates))
        coverage = {
            c: sum(1 for d in sorted_dates if c in prices_by_date[d]) for c in all_codes
        }
        eligible_codes = [c for c in all_codes if coverage[c] >= min_coverage]
        if len(eligible_codes) < top_k:
            eligible_codes = sorted(all_codes, key=lambda c: coverage[c], reverse=True)[
                : max(top_k, len(all_codes))
            ]

        # Keep only dates where EVERY eligible code traded: no synthetic
        # zero-return days from forward-filled prices.
        aligned_dates = [
            d
            for d in sorted_dates
            if all(c in prices_by_date[d] for c in eligible_codes)
        ]
        if len(aligned_dates) < 40:
            return {
                "success": False,
                "message": "Insufficient overlapping trading dates across candidates.",
            }

        split_idx = max(20, int(len(aligned_dates) * 0.7))
        train_dates = aligned_dates[:split_idx]
        oos_dates = aligned_dates[split_idx:]

        def returns_for(dates: List[str], code: str) -> np.ndarray:
            prices = np.array([prices_by_date[d][code] for d in dates], dtype=float)
            if len(prices) < 2:
                return np.array([], dtype=float)
            return cast(np.ndarray, np.diff(prices) / prices[:-1])

        # Asset selection uses TRAIN returns only, with pairwise correlation cap.
        train_rets = {c: returns_for(train_dates, c) for c in eligible_codes}
        indiv_sharpe = {
            c: (float(self._risk(r).sharpe_ratio()) if len(r) >= 2 else float("-inf"))
            for c, r in train_rets.items()
        }
        selected_codes = self._select_diverse_top_k(
            eligible_codes, train_rets, indiv_sharpe, top_k
        )
        train_mat = np.column_stack([train_rets[c] for c in selected_codes])
        oos_rets = [returns_for(oos_dates, c) for c in selected_codes]
        has_oos = bool(oos_dates) and all(len(r) >= 2 for r in oos_rets)
        oos_mat = np.column_stack(oos_rets) if has_oos else np.empty((0, top_k))

        sectors = [
            str(candidates.get(c, {}).get("sector", "") or "") for c in selected_codes
        ]
        eq_weights = self._solve_slsqp_max_sharpe(
            train_mat, self.risk_free, sectors, self.sector_cap
        )

        # Drawdown budget from the TRAIN segment only; floor rounding prevents
        # rounding UP past the limit. The 75% cash cap is hard.
        raw_returns = self._simulate_portfolio(
            train_mat, eq_weights, 0.0, market=market
        )
        _, raw_mdd, _, _, _ = self._eval_portfolio(raw_returns)
        cash_ratio = 0.0
        feasible = True
        if (
            allow_cash_buffer
            and raw_mdd > max_drawdown_limit
            and max_drawdown_limit > 0
        ):
            required = max_drawdown_limit / raw_mdd
            if required < 0.25:
                feasible = False
                cash_ratio = 0.75
            else:
                equity_scale = math.floor(required * 20.0) / 20.0
                equity_scale = max(0.25, min(1.0, equity_scale))
                cash_ratio = round(min(0.75, max(0.0, 1.0 - equity_scale)), 4)

        in_sample_daily = self._simulate_portfolio(
            train_mat, eq_weights, cash_ratio, market=market
        )
        (
            in_cagr,
            in_mdd,
            in_sharpe,
            in_total,
            in_years,
        ) = self._eval_portfolio(in_sample_daily)
        in_met = in_cagr >= target_cagr and in_mdd <= max_drawdown_limit
        feasible = feasible and in_met

        oos_metrics: Optional[Dict[str, Any]] = None
        if has_oos:
            oos_daily = self._simulate_portfolio(
                oos_mat, eq_weights, cash_ratio, market=market
            )
            o_cagr, o_mdd, o_sharpe, _, _ = self._eval_portfolio(oos_daily)
            oos_metrics = {
                "cagr": round(o_cagr, 4),
                "max_drawdown": round(o_mdd, 4),
                "sharpe": round(o_sharpe, 2),
                "days": int(len(oos_daily)),
                "cost_adjusted": True,
                "execution_lag_bars": 1,
            }

        holdings = []
        trade_tickets = []
        market_lot = int(
            cfg_get(
                f"lot_sizes.{market}",
                lot_size_for_market(market),
            )
        )
        lot_size = max(1, market_lot)
        total_invested = 0.0
        fee_rate = self.commission + self.slippage

        for idx, code in enumerate(selected_codes):
            item = candidates.get(code, {})
            weight = round((1.0 - cash_ratio) * float(eq_weights[idx]), 4)
            latest_price, price_date = self._latest_close(market, code)
            holdings.append(
                {
                    "code": code,
                    "name": item.get("name", code),
                    "sector": item.get("sector", ""),
                    "target_weight": weight,
                    "latest_price": latest_price,
                    "price_date": price_date,
                }
            )
            if latest_price > 0 and capital > 0:
                target_amt = capital * weight
                shares = int(target_amt / latest_price / lot_size) * lot_size
                if shares > 0:
                    gross = shares * latest_price
                    amount = round(gross * (1.0 + fee_rate), 2)
                    total_invested += amount
                    trade_tickets.append(
                        {
                            "code": code,
                            "name": item.get("name", code),
                            "action": "BUY",
                            "shares": shares,
                            "price": round(latest_price, 2),
                            "price_date": price_date,
                            "amount": amount,
                            "est_cost": round(gross * fee_rate, 2),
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
                "risk_free_rate": self.risk_free,
                "sector_cap": self.sector_cap,
                "cost_rate_one_way": self.cost_rate,
                "sell_stamp_tax": self._stamp_tax_for_market(market),
                "universe_source": universe_source,
                "universe_lookahead_free": universe_lookahead_free,
                "train_period": f"{train_dates[0]}~{train_dates[-1]}",
                "oos_period": (
                    f"{oos_dates[0]}~{oos_dates[-1]}" if oos_dates else ""
                ),
            },
            "performance": {
                "in_sample_cagr": round(in_cagr, 4),
                "in_sample_max_drawdown": round(in_mdd, 4),
                "in_sample_sharpe": round(in_sharpe, 2),
                "in_sample_total_return": round(in_total, 4),
                "in_sample_target_met": bool(in_met),
                "oos_cagr": oos_metrics["cagr"] if oos_metrics else None,
                "oos_max_drawdown": (
                    oos_metrics["max_drawdown"] if oos_metrics else None
                ),
                "oos_sharpe": oos_metrics["sharpe"] if oos_metrics else None,
                "oos_days": oos_metrics["days"] if oos_metrics else 0,
                "out_of_sample": oos_metrics,
                "feasible": bool(feasible),
                "cost_adjusted": True,
                "execution_lag_bars": 1,
                "universe_lookahead_free": universe_lookahead_free,
                "backtest_years": round(in_years, 1),
            },
            "allocation": {
                "cash_reserve_ratio": cash_ratio,
                "holdings": holdings,
                "invested_capital": round(total_invested, 2),
                "cash_buffer_amount": round(max(0.0, capital - total_invested), 2),
            },
            "trade_tickets": trade_tickets,
            "summary_commentary": (
                f"SLSQP portfolio of {len(selected_codes)} assets: "
                f"in-sample CAGR {in_cagr * 100:.1f}% / MaxDD {in_mdd * 100:.1f}%, "
                f"OOS CAGR "
                f"{(oos_metrics['cagr'] if oos_metrics else 0.0) * 100:.1f}% "
                f"(cost-adjusted, one-bar lag, target met: "
                f"{'YES' if in_met else 'NO'})."
            ),
        }
