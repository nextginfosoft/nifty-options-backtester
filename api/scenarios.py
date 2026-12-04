"""The "what if Nifty moves" table for an open position.

Two columns per move:
  * at expiry: exact. Each leg is worth its intrinsic value at the new Nifty level, so this needs no model.
  * now: an estimate. Every leg is re-priced with Black-Scholes at the new Nifty level, keeping that leg's own implied
    volatility (worked out from its live price) and today's time left. Mid prices, before fees. Real prices will differ,
    most when volatility moves with the market, so treat it as a guide to size, not a promise.
Theta is the same re-pricing one calendar day later at an unchanged Nifty: what the position earns from time passing.
"""

from __future__ import annotations

from math import erf, exp, log, sqrt
from typing import Any, Dict, List, Optional

RISK_FREE = 0.065
MOVES_PCT = (-3.0, -2.0, -1.0, 0.0, 1.0, 2.0, 3.0)
DEFAULT_SIGMA = 0.16


def _cdf(x: float) -> float:
    return 0.5 * (1.0 + erf(x / sqrt(2.0)))


def intrinsic(kind: str, strike: float, spot: float) -> float:
    return max(strike - spot, 0.0) if kind == "PE" else max(spot - strike, 0.0)


def bs_price(spot: float, strike: float, t_years: float, sigma: float, kind: str) -> float:
    if t_years <= 0 or sigma <= 0:
        return intrinsic(kind, strike, spot)
    root = sigma * sqrt(t_years)
    d1 = (log(spot / strike) + (RISK_FREE + 0.5 * sigma * sigma) * t_years) / root
    d2 = d1 - root
    if kind == "CE":
        return spot * _cdf(d1) - strike * exp(-RISK_FREE * t_years) * _cdf(d2)
    return strike * exp(-RISK_FREE * t_years) * _cdf(-d2) - spot * _cdf(-d1)


def implied_vol(price: float, spot: float, strike: float, t_years: float, kind: str) -> Optional[float]:
    """Volatility that makes Black-Scholes match a market price, or None when the price has no time value to fit."""
    if t_years <= 0 or price <= intrinsic(kind, strike, spot) + 0.05:
        return None
    lo, hi = 0.02, 3.0
    if bs_price(spot, strike, t_years, hi, kind) < price:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        if bs_price(spot, strike, t_years, mid, kind) < price:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def build(legs: List[Dict[str, Any]], entry_credit: float, units: int, spot: float, dte: int,
          fallback_vol: Optional[float] = None) -> Dict[str, Any]:
    """``legs`` need action, strike, option_type and (optionally) ltp. Returns the table and theta per day."""
    t_now = max(dte, 0.25) / 365.0
    sigmas: List[float] = []
    fitted = 0
    for leg in legs:
        iv = implied_vol(float(leg["ltp"]), spot, float(leg["strike"]), t_now, leg["option_type"]) if leg.get("ltp") else None
        if iv is not None:
            fitted += 1
        sigmas.append(iv if iv is not None else (fallback_vol or DEFAULT_SIGMA))

    def pnl_at(s: float, t: float, expiry: bool) -> float:
        sold = bought = 0.0
        for leg, sig in zip(legs, sigmas):
            v = intrinsic(leg["option_type"], float(leg["strike"]), s) if expiry else bs_price(s, float(leg["strike"]), t, sig, leg["option_type"])
            if leg["action"] == "SELL":
                sold += v
            else:
                bought += v
        return (entry_credit - (sold - bought)) * units

    # a spread can never make more or lose more than at expiry, so keep the estimate inside that range
    ends = [pnl_at(spot * (1 + m / 100.0), 0.0, True) for m in (-50.0, 0.0, 50.0)] + [pnl_at(float(l["strike"]), 0.0, True) for l in legs]
    floor, ceil = min(ends), max(ends)
    rows = []
    for m in MOVES_PCT:
        s = spot * (1 + m / 100.0)
        rows.append({"move_pct": m, "spot": round(s, 1), "pnl_now": round(min(max(pnl_at(s, t_now, False), floor), ceil), 0),
                     "pnl_expiry": round(pnl_at(s, 0.0, True), 0)})
    theta = None
    if dte >= 1:
        theta = round(pnl_at(spot, t_now - 1.0 / 365.0, False) - pnl_at(spot, t_now, False), 0)
    return {"rows": rows, "theta_per_day": theta, "spot": round(spot, 1), "legs_fitted": fitted, "legs": len(legs),
            "note": "Now column: estimate at mid prices with each leg's own volatility held constant, before fees. Expiry column: exact."}
