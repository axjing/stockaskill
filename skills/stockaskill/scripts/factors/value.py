"""Value factor: PE/PB/dividend yield composite valuation."""

from typing import Any, Dict, List

from factors.base import Factor


class ValueFactor(Factor):
    """Composite valuation factor.

    Lower PE/PB and higher dividend yield produce higher scores.
    Industry-relative PE adjustment applied when industry data available.
    """

    @property
    def name(self) -> str:
        return "value"

    def compute(
        self,
        fundamentals: Dict[str, Any],
        kline: List[Dict[str, Any]],
        market: str = "A",
    ) -> float:
        pe = self._safe_opt(fundamentals.get("pe_ttm"))
        pb = self._safe_opt(fundamentals.get("pb"))
        dy = self._safe_opt(fundamentals.get("dividend_yield"))

        pe_min, pe_max = self._range("pe", market)
        pb_min, pb_max = self._range("pb", market)
        _, dy_max = self._range("dy", market)

        weighted = 0.0
        weight_sum = 0.0

        # PE score: lower is better (invert percentile)
        if pe is not None:
            pe_score = (
                max(0.0, min(1.0, 1.0 - (pe - pe_min) / (pe_max - pe_min)))
                if pe > 0 and pe_max > pe_min
                else 0.0
            )
            weighted += pe_score * 0.45
            weight_sum += 0.45

        # PB score: lower is better
        if pb is not None:
            pb_score = (
                max(0.0, min(1.0, 1.0 - (pb - pb_min) / (pb_max - pb_min)))
                if pb > 0 and pb_max > pb_min
                else 0.0
            )
            weighted += pb_score * 0.35
            weight_sum += 0.35

        # Dividend yield score: higher is better
        if dy is not None:
            dy_score = max(0.0, min(1.0, dy / dy_max)) if dy_max > 0 else 0.0
            weighted += dy_score * 0.20
            weight_sum += 0.20

        if weight_sum <= 0:
            return 0.5
        return min(1.0, max(0.0, weighted / weight_sum))
