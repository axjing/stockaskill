"""Position sizing models: score-based sizing and fixed-fraction risk sizing.

The ``kelly_fraction`` helper implements the Kelly criterion for callers that
have *empirical* win rates and payoff ratios. Strategy scores are NOT a
substitute for those estimates, so ``compute_position`` deliberately uses a
transparent score-based fraction instead of fabricating Kelly inputs.
"""

from models import Position


def kelly_fraction(win_prob: float, avg_win: float, avg_loss: float) -> float:
    """Calculate a half-Kelly fraction from empirical trade statistics.

    Callers must supply measured win rate and average win/loss amounts. Passing
    values inferred from a strategy score would produce false precision.

    Args:
        win_prob: Empirically measured probability of winning [0, 1].
        avg_win: Empirically measured average win amount (positive).
        avg_loss: Empirically measured average loss amount (positive).

    Returns:
        Half-Kelly fraction f = 0.5 * (bp - q) / b, clipped to [0, 0.25].
    """
    if avg_loss <= 0 or win_prob <= 0:
        return 0.0
    b = avg_win / avg_loss  # odds
    p = win_prob
    q = 1 - p
    f = (b * p - q) / b
    # Use half-Kelly for safety, cap at 25%
    return max(0, min(0.25, f * 0.5))


def fixed_fraction(
    capital: float,
    risk_per_trade: float = 0.02,
    stop_loss_pct: float = 0.05,
) -> float:
    """Calculate position size using fixed fraction method.

    Args:
        capital: Total portfolio capital.
        risk_per_trade: Max risk per trade as fraction of capital.
        stop_loss_pct: Stop loss percentage.

    Returns:
        Position size in currency units.
    """
    if stop_loss_pct <= 0:
        return capital * risk_per_trade
    return (capital * risk_per_trade) / stop_loss_pct


def lot_size_for_market(market: str) -> int:
    """Return standard minimum trading lot size for a market."""
    return 100 if str(market).upper() in ("A", "FUND", "HK") else 1


def round_shares_for_allocation(
    allocation: float, current_price: float, market: str = "A"
) -> int:
    """Convert capital allocation into market board-lot shares."""
    if allocation <= 0 or current_price <= 0:
        return 0
    raw_shares = int(allocation / current_price + 1e-9)
    lot = lot_size_for_market(market)
    return (raw_shares // lot) * lot


def compute_position(
    code: str,
    name: str,
    market: str,
    capital: float,
    score: float,
    current_price: float,
    method: str = "score",
    max_weight: float = 0.20,
    target_weight: float | None = None,
) -> Position:
    """Compute position sizing for a stock.

    When *target_weight* is provided (e.g. portfolio-level weights resolved by
    ``PortfolioBuilder``), allocation uses ``min(target_weight, max_weight)``
    directly and records actual invested weight ``shares * price / capital``
    so weight and shares never diverge. Otherwise, standalone single-stock
    sizing uses a bounded ``min(0.20, max_weight, score / 100 * 0.20)`` cap.

    Args:
        code: Stock code.
        name: Stock name.
        market: Market identifier.
        capital: Total portfolio capital.
        score: Strategy score (0-100).
        current_price: Current stock price.
        method: 'score' (or legacy 'kelly' alias) or 'fixed'.
        max_weight: Maximum position weight.
        target_weight: Pre-resolved portfolio target weight in [0, 1].

    Returns:
        Position dataclass instance.
    """
    if current_price <= 0 or capital <= 0:
        return Position(
            code=code,
            name=name,
            market=market,
            weight=0,
            shares=0,
            cost=0,
            current_price=0,
        )

    if target_weight is not None:
        weight = min(max_weight, max(0.0, float(target_weight)))
    else:
        # Transparent score-based heuristic: 20% of capital at score=100,
        # 10% at score=50. No win-rate/payoff figures are invented. The legacy
        # "kelly" and "fixed" method names both resolve to this sizing rule.
        weight = min(0.20, max(0.0, score / 100.0 * 0.20))
        weight = min(weight, max_weight)

    allocation = capital * weight
    shares = round_shares_for_allocation(allocation, current_price, market)
    actual_weight = (shares * current_price) / capital if shares > 0 else 0.0

    return Position(
        code=code,
        name=name,
        market=market,
        weight=actual_weight if target_weight is not None else weight,
        shares=shares,
        cost=current_price,
        current_price=current_price,
    )
