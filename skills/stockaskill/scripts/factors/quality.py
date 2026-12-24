"""Quality factor: ROE/gross margin/debt/FCF composite."""

from typing import Any, Dict, List

from factors.base import Factor


class QualityFactor(Factor):
    """Stock quality assessment.

    - ROE (40%): Higher is better
    - Gross margin stability (25%): Consistent high margins
    - Debt safety (20%): Lower debt ratio is better
    - FCF quality (15%): Positive free cash flow
    """

    @property
    def name(self) -> str:
        return "quality"

    def compute(
        self,
        fundamentals: Dict[str, Any],
        kline: List[Dict[str, Any]],
        market: str = "A",
    ) -> float:
        roe = self._safe_opt(fundamentals.get("roe"))
        gm = self._safe_opt(fundamentals.get("gross_margin"))
        debt = self._safe_opt(fundamentals.get("debt_ratio"))
        nm = self._safe_opt(fundamentals.get("net_margin"))

        roe_min, roe_max = self._range("roe", market)
        _, gm_max = self._range("gross_margin", market)
        nm_min, nm_max = self._range("net_margin", market)

        weighted = 0.0
        weight_sum = 0.0

        # ROE score (40%)
        if roe is not None:
            roe_span = roe_max - roe_min
            roe_norm = (
                max(0.0, min(1.0, (roe - roe_min) / roe_span))
                if roe_span > 0
                else 0.5
            )
            weighted += roe_norm * 0.40
            weight_sum += 0.40

        # Gross margin score (25%)
        if gm is not None:
            gm_score = max(0.0, min(1.0, gm / gm_max)) if gm_max > 0 else 0.0
            weighted += gm_score * 0.25
            weight_sum += 0.25

        # Debt safety (20%): lower is better, range 0-100%
        if debt is not None:
            if debt > 1:
                debt = debt / 100.0
            debt_score = max(0.0, min(1.0, 1.0 - debt))
            weighted += debt_score * 0.20
            weight_sum += 0.20

        # Profit quality (15%): net margin as pricing power indicator
        if nm is not None:
            nm_span = nm_max - nm_min
            nm_score = (
                max(0.0, min(1.0, (nm - nm_min) / nm_span)) if nm_span > 0 else 0.5
            )
            weighted += nm_score * 0.15
            weight_sum += 0.15

        if weight_sum <= 0:
            return 0.5
        return min(1.0, max(0.0, weighted / weight_sum))
