"""The same-day (intraday) paper track.

One frozen rule from the draft pre-registration (docs/preregistration_intraday.md), used here ONLY to generate
suggestions that a person approves: a NIFTY iron condor (the repo's own strikes), suggested at the first check from
11:30 IST on any trading day (until 12:00), on the nearest weekly expiry (expiry day itself counts, 0 DTE).
Paper fills: shorts at the bid, longs at the ask, both on entry and on exit.

Exits (evaluated every minute while the market is open, on the cost to close at the live ask/bid):
  stop      loss >= 1.0 x the entry credit
  target    profit >= 50% of the entry credit
  time      15:15 IST at the latest
  carried   a position found still open on a later day is closed at the next opportunity

There is NO demonstrated edge for this rule. It exists to collect honest paper results and is labelled that way.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any, Dict, Tuple

from backtester.weekly_exit_policy import WEEKLY_IC
from config import WeeklyBacktestConfig
from data.expiry_calendar import get_next_weekly_expiry
from api.autotrader import AutoTrader, LegKey, trading_days_held

ENTRY_FROM, ENTRY_UNTIL = time(11, 30), time(12, 0)
TIME_EXIT = time(15, 15)
STOP_MULTIPLE = 1.0
TARGET_FRACTION = 0.5
DEFAULT_LOTS = 2
SUGGESTION_MINUTES = 20
RISK_CAP_PCT = 2.0          # maximum loss of one trade within 2% of the account


class IntradayTrader(AutoTrader):
    entry_from, entry_until = ENTRY_FROM, ENTRY_UNTIL
    entry_weekdays = (0, 1, 2, 3, 4)
    default_lots = DEFAULT_LOTS
    suggestion_minutes = SUGGESTION_MINUTES
    risk_cap_pct = RISK_CAP_PCT
    schedule_info = {"entry_days": "Mon-Fri", "entry_window": "11:30-12:00 IST",
                     "rule": "iron condor, stop 1x credit, target 50% of credit, out by 15:15"}

    def _pick_expiry(self, today: date, wc: WeeklyBacktestConfig) -> Tuple[date, int]:
        exp = get_next_weekly_expiry(today - timedelta(days=1))[0]      # nearest expiry on or after today
        return exp, (exp - today).days

    def _pick_strategy(self, vix: float, ret5: Any) -> str:
        return WEEKLY_IC

    def _strategy_ok(self, strat: Any, spot: float, vix: float, row: Dict[str, Any]) -> bool:
        return True       # the weekly "should enter" screen is not part of the intraday rule; only the VIX band applies

    def _exit_decision(self, t: Dict[str, Any], now: datetime, snap: Dict[str, float], q: Dict[LegKey, Dict[str, Any]],
                       *, persist: bool) -> Dict[str, Any]:
        today, expiry = now.date(), date.fromisoformat(t["expiry_date"])
        keys = [(expiry, float(l["strike"]), l["option_type"]) for l in t["legs"]]
        missing = [k for k in keys if k not in q]
        if missing:
            return {"missing": len(missing), "keys": keys}
        debit, _ = self._exit_fills(t, keys, q)
        credit = float(t["entry_credit"])
        per_unit = credit - debit
        reason = ""
        if date.fromisoformat(t["entry_date"]) < today:
            reason = "carried_over"
        elif now.time() >= TIME_EXIT:
            reason = "time_exit"
        elif credit > 0 and per_unit <= -STOP_MULTIPLE * credit:
            reason = "stop_loss"
        elif credit > 0 and per_unit >= TARGET_FRACTION * credit:
            reason = "profit_target"
        return {"missing": 0, "keys": keys, "should_exit": bool(reason), "reason": reason, "dte": (expiry - today).days,
                "held": trading_days_held(date.fromisoformat(t["entry_date"]), today)}
