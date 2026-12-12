"""Automatic PAPER trader for the weekly track. It never places orders.

Decisions reuse the repo's own code, so behaviour matches the documented strategy:
  * strategy choice  : backtester.weekly_exit_policy.select_weekly_strategy_name
  * entry rule       : WeeklyIronCondor / WeeklyPutCreditSpread .should_enter(...)  (same gates as the CLI)
  * strikes          : strategy.generate_legs(spot, vix, dte)  (strikes only; premiums come from live quotes)
  * expiry           : data.expiry_calendar.get_weekly_expiry_in_range(today, 3, 8)
  * exits            : backtester.weekly_exit_policy.check_weekly_exit  (profit target, stop, breach, DTE limit,
                       iron-condor trailing delta / trend reversal / max hold), evaluated on live prices

Paper fills use live Kite bid/ask, conservatively: short legs fill at the bid, long legs at the ask, on
entry; closing buys shorts back at the ask and sells longs at the bid. Exit DECISIONS use mid prices.

The only external calls are quote reads (KiteFeed). There is no order code anywhere in this module.

Schedule (IST): entry check Mon/Tue 11:05-12:55 (one decision per day; transient problems retry inside the
window), exit checks every minute 09:15-15:30, daily log at 16:30. Everything is written to the ledger and an
event timeline for human review.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import threading
from dataclasses import asdict
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from backtester.weekly_exit_policy import (
    WEEKLY_IC, WeeklyExitTracker, build_tracker, check_weekly_exit, select_weekly_strategy_name, update_tracker,
)
from config import CostModel, WeeklyBacktestConfig
from data.expiry_calendar import get_weekly_expiry_in_range, is_trading_day
from starlette.concurrency import run_in_threadpool
from strategies.base import Leg, Trade, TradeAction
from strategies.weekly_strategies import WeeklyIronCondor, WeeklyPutCreditSpread
from utils.market_clock import is_market_hours, market_day_gate

logger = logging.getLogger(__name__)

AUTO_JOURNAL = "AUTO"
SUG_WEEKLY_JOURNAL, SUG_INTRADAY_JOURNAL = "SUGW", "SUGI"     # suggest-then-approve paper tracks (separate accounts)
DEFAULT_LOTS, MIN_LOTS, MAX_LOTS = 15, 1, 30
ENTRY_FROM, ENTRY_UNTIL = time(11, 5), time(12, 55)
EXPIRY_BACKSTOP = time(15, 15)
EXIT_FROM, EXIT_UNTIL = time(9, 16), time(15, 30)   # exits are only evaluated while the market is open
DAILY_LOG_AT = time(16, 30)
TICK_SECONDS = 60
MIN_NET_CREDIT = 5.0              # rupees per unit; below this the trade is not worth taking
MAX_LEG_SPREAD_PCT = 0.35         # skip a leg whose (ask - bid) / mid exceeds this when mid >= MIN_MID_FOR_CHECK
MIN_MID_FOR_CHECK = 10.0
DD_PAUSE_PCT = 15.0               # pause new entries at this drawdown (the repo's pause rule)
MAX_CONSECUTIVE_ERRORS = 5
DATA_MAX_AGE_DAYS = 6
SUGGESTION_MAX_CREDIT_DRIFT = 0.25   # approve refuses when the live credit differs from the suggested one by more than this
RISK_FREE = 0.065

KV_ENABLED, KV_PAUSED, KV_LOTS = "auto.enabled", "auto.paused_reason", "auto.lots"
KV_ERRORS, KV_SETTLED_DAY, KV_DAILY_LOG_DAY = "auto.consecutive_errors", "auto.settled_day", "auto.daily_log_day"
KV_LAST_TICK, KV_TRACKER = "auto.last_tick", "auto.tracker."
KV_NOQUOTE_AT = "auto.noquote_at"

LegKey = Tuple[date, float, str]


class FeedError(Exception):
    """Live quotes are unavailable (not configured / not connected / token expired / API error)."""


# ------------------------------------------------------------------------------------ feeds
class KiteFeed:
    """Read-only quote source backed by Kite Connect (quotes and the instrument list only)."""

    def _adapter(self):
        if not (os.getenv("KITE_API_KEY") and os.getenv("KITE_API_SECRET")):
            raise FeedError("Kite is not configured on the server")
        if not os.getenv("KITE_ACCESS_TOKEN"):
            raise FeedError("Kite is not connected today")
        from data.kite_adapter import KiteFyersAdapter

        return KiteFyersAdapter()

    @staticmethod
    def _wrap(exc: Exception) -> FeedError:
        if exc.__class__.__name__ in ("TokenException", "PermissionException"):
            return FeedError("Kite token expired")
        return FeedError(f"quote request failed ({exc.__class__.__name__})")

    def snapshot(self) -> Dict[str, float]:
        adapter = self._adapter()
        try:
            resp = adapter.quotes({"symbols": "NSE:NIFTY50-INDEX,NSE:INDIAVIX-INDEX"})
        except Exception as exc:  # noqa: BLE001
            raise self._wrap(exc)
        if resp.get("s") != "ok":
            raise FeedError("Kite token expired" if resp.get("code") == -15 else "index quote failed")
        vals = {i["n"]: i["v"].get("lp") for i in resp["d"]}
        spot, vix = vals.get("NSE:NIFTY50-INDEX"), vals.get("NSE:INDIAVIX-INDEX")
        if not spot or not vix:
            raise FeedError("incomplete index quotes")
        return {"spot": float(spot), "vix": float(vix)}

    def leg_quotes(self, legs: List[LegKey]) -> Dict[str, Any]:
        adapter = self._adapter()
        try:
            return adapter.leg_quotes(legs)
        except Exception as exc:  # noqa: BLE001
            raise self._wrap(exc)

    def margin_estimate(self, legs: List[Tuple[date, float, str, str]], quantity: int) -> float:
        adapter = self._adapter()
        try:
            return adapter.basket_margin(legs, quantity)
        except Exception as exc:  # noqa: BLE001
            if exc.__class__.__name__ in ("TokenException", "PermissionException"):
                raise FeedError("Kite token expired")
            raise FeedError(f"margin request failed ({exc.__class__.__name__})")


class ServerData:
    """Read-only view of the dashboard's cached daily market data (previous completed session)."""

    def __init__(self, state: Dict[str, Any]):
        self._s = state

    def latest_row(self):
        return self._s.get("latest_row")

    def as_of(self) -> Optional[date]:
        name = getattr(self.latest_row(), "name", None)
        return name.date() if hasattr(name, "date") else None

    def nifty_close_on(self, day: date) -> Optional[float]:
        df = self._s.get("market_df")
        if df is None or "nifty_close" not in df.columns:
            return None
        try:
            idx = df.index.normalize() if hasattr(df.index, "normalize") else df.index
            hit = df.loc[idx == _ts(day), "nifty_close"].dropna()
            return float(hit.iloc[-1]) if len(hit) else None
        except Exception:  # noqa: BLE001
            return None

    def return_5d_fallback(self) -> Optional[float]:
        df = self._s.get("market_df")
        if df is None or "nifty_close" not in df.columns:
            return None
        closes = df["nifty_close"].dropna()
        return float(closes.iloc[-1] / closes.iloc[-6] - 1.0) if len(closes) > 5 else None


def _ts(day: date):
    import pandas as pd

    return pd.Timestamp(day)


# ------------------------------------------------------------------------------------ helpers
def _isnan(x: Any) -> bool:
    try:
        return x is None or math.isnan(float(x))
    except (TypeError, ValueError):
        return True


def _mid(q: Dict[str, Any]) -> float:
    bid, ask, ltp = float(q.get("bid") or 0), float(q.get("ask") or 0), float(q.get("lp") or 0)
    return (bid + ask) / 2 if bid > 0 and ask > 0 else ltp


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    return obj


def fees_for(credit: float, n_legs: int, lots: int, lot_size: int) -> float:
    """Statutory charges + brokerage for the round trip (slippage is already in the bid/ask fills)."""
    cm = CostModel()
    qty = lots * lot_size
    notional = abs(credit) * qty
    brokerage = cm.brokerage_per_order * n_legs * 2
    total = (notional * (cm.stt_on_sell_pct + cm.exchange_txn_pct + cm.sebi_turnover_pct + cm.stamp_duty_buy_pct) / 100
             + brokerage + brokerage * cm.gst_on_brokerage_pct / 100)
    return round(total, 2)


def trading_days_held(entry: date, today: date) -> int:
    """Trading sessions after the entry day up to and including today (entry day = 0)."""
    n, d = 0, entry
    while d < today:
        d += timedelta(days=1)
        if is_trading_day(d):
            n += 1
    return n


def intrinsic(option_type: str, strike: float, spot: float) -> float:
    return max(strike - spot, 0.0) if option_type == "PE" else max(spot - strike, 0.0)


def _strategy_for(name: str, lots: int, lot_size: int):
    return (WeeklyIronCondor if name == WEEKLY_IC else WeeklyPutCreditSpread)(lots=lots, lot_size=lot_size)


# ------------------------------------------------------------------------------------ engine
class SuggestionError(Exception):
    """A suggestion cannot be approved (expired, already decided, market moved, position open). The message is shown to the user."""


class AutoTrader:
    """The automatic paper trader. With ``approval=True`` it never opens a position by itself: it records a
    suggestion that a person approves or rejects, and manages the exits of what was approved. Each instance has
    its own journal (account), settings keys and event timeline, so tracks never mix."""

    # entry schedule (subclasses and tracks override these)
    entry_from, entry_until = ENTRY_FROM, ENTRY_UNTIL
    entry_weekdays: Tuple[int, ...] = (0, 1)
    default_lots = DEFAULT_LOTS
    suggestion_minutes: Optional[int] = None        # None: a suggestion lives until the entry window closes
    risk_cap_pct: Optional[float] = None            # cap lots so the maximum loss stays within this share of the account
    schedule_info = {"entry_days": "Mon, Tue", "entry_window": "11:05-12:55 IST"}

    def __init__(self, ledger, feed, data, *, lot_size: int = 65, initial_capital: float = 2_500_000.0,
                 regime_fn: Optional[Callable[[float], str]] = None, journal_id: str = AUTO_JOURNAL,
                 kv_prefix: str = "auto", approval: bool = False, label: str = "",
                 notify: Optional[Callable[[str], Any]] = None):
        self.ledger, self.feed, self.data = ledger, feed, data
        self.lot_size, self.initial_capital = lot_size, initial_capital
        self.regime_fn = regime_fn or (lambda vix: "")
        self.journal_id, self.kv_prefix, self.approval, self.label = journal_id, kv_prefix, approval, label
        self.notify = notify
        self._lock = threading.RLock()

    # ---------------------------------------------------------------- settings
    def _key(self, key: str) -> str:
        return self.kv_prefix + key[4:] if key.startswith("auto.") else key

    def _kv(self, key: str, default: str = "") -> str:
        return self.ledger.kv_get(self._key(key), default) or default

    def _kget(self, key: str) -> Optional[str]:
        return self.ledger.kv_get(self._key(key))

    def _kset(self, key: str, value: str) -> None:
        self.ledger.kv_set(self._key(key), value)

    def _kdel(self, key: str) -> None:
        self.ledger.kv_delete(self._key(key))

    def _has_event(self, day: str, code: str) -> bool:
        return self.ledger.has_event(day, code, journal_id=self.journal_id)

    # hooks a track can change -------------------------------------------------
    def _pick_expiry(self, today: date, wc: WeeklyBacktestConfig) -> Tuple[Optional[date], int]:
        return get_weekly_expiry_in_range(today, wc.min_dte_entry, wc.max_dte_entry)

    def _pick_strategy(self, vix: float, ret5: Optional[float]) -> str:
        return select_weekly_strategy_name(vix, ret5)

    def _strategy_ok(self, strat: Any, spot: float, vix: float, row: Dict[str, Any]) -> bool:
        return strat.should_enter(spot, vix, row) is TradeAction.ENTER

    @property
    def enabled(self) -> bool:
        return self._kv(KV_ENABLED, "0") == "1"

    @property
    def paused_reason(self) -> str:
        return self._kv(KV_PAUSED, "")

    @property
    def lots(self) -> int:
        try:
            return max(MIN_LOTS, min(MAX_LOTS, int(self._kv(KV_LOTS, str(self.default_lots)))))
        except ValueError:
            return self.default_lots

    def _ensure_journal(self) -> None:
        try:
            self.ledger.get_journal(self.journal_id)
        except Exception:  # noqa: BLE001 - NotFound
            self.ledger.create_journal(self.journal_id, self.label or "Auto paper trader", self.initial_capital, "weekly",
                                       "Managed by the automatic paper trader. Do not edit by hand." if not self.approval else
                                       "Suggest-then-approve paper track. Positions here were approved by hand; exits are automatic.")

    def _event(self, now: datetime, kind: str, code: str, message: str, trade_id: Optional[str] = None,
               data: Optional[Dict[str, Any]] = None) -> None:
        msg = f"[{self.label}] {message}" if self.label else message
        self.ledger.add_event(now.isoformat(timespec="seconds"), kind, code, msg, trade_id, _jsonable(data) if data else None,
                              journal_id=self.journal_id)

    def enable(self, now: datetime, lots: Optional[int] = None) -> None:
        with self._lock:
            self._ensure_journal()
            if lots is not None:
                self.set_lots(now, lots)
            self._kset(KV_ENABLED, "1")
            self._kset(KV_PAUSED, "")
            self._kset(KV_ERRORS, "0")
            self._event(now, "INFO", "ENABLED", f"Auto paper trader turned on ({self.lots} lots, journal {self.journal_id})")

    def disable(self, now: datetime) -> None:
        with self._lock:
            self._kset(KV_ENABLED, "0")
            open_n = len(self.ledger.list_trades(self.journal_id, "open")) if self._journal_exists() else 0
            self._event(now, "INFO", "DISABLED", "Auto paper trader turned off" + (
                f". {open_n} open position(s) are no longer managed automatically" if open_n else ""))

    def pause(self, now: datetime, reason: str, message: Optional[str] = None) -> None:
        with self._lock:
            self._kset(KV_PAUSED, reason)
            self._event(now, "PAUSE", reason, message or f"New entries paused ({reason}). Open positions are still managed.")

    def resume(self, now: datetime) -> None:
        with self._lock:
            self._kset(KV_PAUSED, "")
            self._kset(KV_ERRORS, "0")
            self._event(now, "INFO", "RESUMED", "New entries resumed")

    def set_lots(self, now: datetime, lots: int) -> None:
        if not MIN_LOTS <= lots <= MAX_LOTS:
            raise ValueError(f"lots must be between {MIN_LOTS} and {MAX_LOTS}")
        self._kset(KV_LOTS, str(lots))
        self._event(now, "INFO", "LOTS", f"Lots per trade set to {lots}")

    def _journal_exists(self) -> bool:
        try:
            self.ledger.get_journal(self.journal_id)
            return True
        except Exception:  # noqa: BLE001
            return False

    # ---------------------------------------------------------------- the tick
    def tick_sync(self, now: datetime) -> None:
        """One pass of the schedule. Safe to call every minute; each step is guarded independently."""
        with self._lock:
            self._kset(KV_LAST_TICK, now.isoformat(timespec="seconds"))
            if self.approval:
                try:
                    self.expire_stale(now)
                except Exception as exc:  # noqa: BLE001
                    logger.error("Suggestion expiry failed: %s", exc.__class__.__name__)
            if not self.enabled and not (self.approval and self._journal_exists()):
                return
            self._ensure_journal()
            failed = False
            steps = [("settle", self._settle_expired), ("exits", self._manage_exits)]
            if self.enabled:
                steps += [("entry", self._try_entry), ("daily_log", self._daily_log)]
            for name, step in steps:
                try:
                    step(now)
                except Exception as exc:  # noqa: BLE001
                    failed = True
                    self._record_error(now, name, exc)
            if not failed:
                self._kset(KV_ERRORS, "0")      # errors must be consecutive TICKS, so reset only on a clean tick

    def _record_error(self, now: datetime, step: str, exc: Exception) -> None:
        n = int(self._kv(KV_ERRORS, "0") or 0) + 1
        self._kset(KV_ERRORS, str(n))
        logger.error("Auto trader step %s failed: %s", step, exc.__class__.__name__)
        self._event(now, "ERROR", "EXCEPTION", f"{step}: {exc.__class__.__name__}: {str(exc)[:160]}")
        if n >= MAX_CONSECUTIVE_ERRORS and not self.paused_reason:
            self.pause(now, "ERRORS", f"{n} errors in a row. New entries paused; open positions are still managed.")

    def _throttled_event(self, now: datetime, kind: str, code: str, message: str, minutes: int = 10) -> None:
        last = self._kv(KV_NOQUOTE_AT + "." + code, "")
        if last:
            try:
                if now - datetime.fromisoformat(last) < timedelta(minutes=minutes):
                    return
            except ValueError:
                pass
        self._kset(KV_NOQUOTE_AT + "." + code, now.isoformat(timespec="seconds"))
        self._event(now, kind, code, message)

    # ---------------------------------------------------------------- entry
    def plan_entry(self, now: datetime, *, enforce_schedule: bool = True) -> Dict[str, Any]:
        """Work out what an entry would be right now. No side effects: used for the real entry and for the preview."""
        today = now.date()
        blocks: List[Dict[str, str]] = []

        def skip(code: str, message: str, transient: bool = False, **extra: Any) -> Dict[str, Any]:
            return {"decision": "SKIP", "code": code, "message": message, "transient": transient,
                    "blocks": blocks, **extra}

        closed = market_day_gate(today)
        if closed:
            blocks.append({"code": "MARKET_CLOSED", "message": closed})
        elif today.weekday() not in self.entry_weekdays:
            days = ", ".join(("Mon", "Tue", "Wed", "Thu", "Fri")[d] for d in self.entry_weekdays)
            blocks.append({"code": "WEEKDAY_NOT_ENTRY_DAY",
                           "message": f"Entries are {days} only (today is {today:%A})"})
        if not (self.entry_from <= now.time() <= self.entry_until):
            blocks.append({"code": "OUTSIDE_WINDOW",
                           "message": f"Entry checks run {self.entry_from:%H:%M}-{self.entry_until:%H:%M} IST"})
        if self.ledger.list_trades(self.journal_id, "open") if self._journal_exists() else []:
            blocks.append({"code": "POSITION_OPEN", "message": "One open position at a time (phase 1 rule)"})
        if enforce_schedule and blocks:
            return skip(blocks[0]["code"], blocks[0]["message"], transient=blocks[0]["code"] == "OUTSIDE_WINDOW")

        row, as_of = self.data.latest_row(), self.data.as_of()
        if row is None or as_of is None:
            return skip("DATA_LOADING", "Market data is not loaded yet", transient=True)
        if (today - as_of).days > DATA_MAX_AGE_DAYS:
            return skip("STALE_DATA", f"Market data is as of {as_of}, older than {DATA_MAX_AGE_DAYS} days", transient=True)

        try:
            snap = self.feed.snapshot()
        except FeedError as exc:
            return skip("NO_QUOTES", f"Live index quotes unavailable: {exc}", transient=True)
        spot, vix = snap["spot"], snap["vix"]
        inputs = {"spot": spot, "vix": vix, "data_as_of": as_of}

        wc = WeeklyBacktestConfig()
        if vix < wc.min_vix_entry:
            return skip("VIX_TOO_LOW", f"VIX {vix:.2f} is below the minimum {wc.min_vix_entry}", inputs=inputs)
        if vix > wc.max_vix_entry:
            return skip("VIX_TOO_HIGH", f"VIX {vix:.2f} is above the maximum {wc.max_vix_entry}", inputs=inputs)
        expiry, dte = self._pick_expiry(today, wc)
        if expiry is None:
            return skip("NO_EXPIRY_IN_WINDOW", f"No weekly expiry within {wc.min_dte_entry}-{wc.max_dte_entry} DTE", inputs=inputs)

        ret5 = row.get("nifty_return_5d", None)
        if _isnan(ret5):
            ret5 = self.data.return_5d_fallback()
        name = self._pick_strategy(vix, None if _isnan(ret5) else ret5)
        inputs.update(ret_5d=None if _isnan(ret5) else float(ret5), strategy=name, expiry=expiry, dte=dte)
        lots = self.lots
        strat = _strategy_for(name, lots, self.lot_size)
        row_dict = row.to_dict() if hasattr(row, "to_dict") else dict(row)
        if not self._strategy_ok(strat, spot, vix, row_dict):
            return skip("STRATEGY_DECLINED", f"{name} declined entry (VIX {vix:.2f}, 5-day return "
                        f"{'n/a' if _isnan(ret5) else format(float(ret5), '.1%')})", inputs=inputs)

        legs = strat.generate_legs(spot, vix, max(dte, 1), RISK_FREE)    # strikes need at least 1 day (expiry day itself is 0)
        keys: List[LegKey] = [(expiry, float(l.strike), l.option_type) for l in legs]
        try:
            quotes = self.feed.leg_quotes(keys)
        except FeedError as exc:
            return skip("NO_QUOTES", f"Option quotes unavailable: {exc}", transient=True, inputs=inputs)

        fills: List[Dict[str, Any]] = []
        for leg, key in zip(legs, keys):
            q = quotes["legs"].get(key)
            label = f"{'SELL' if leg.is_short else 'BUY'} {int(leg.strike)}{leg.option_type}"
            if q is None:
                return skip("NO_LIQUIDITY", f"No live quote for {label}", transient=True, inputs=inputs)
            bid, ask = float(q.get("bid") or 0), float(q.get("ask") or 0)
            price = bid if leg.is_short else ask
            if price <= 0:
                return skip("NO_LIQUIDITY", f"No {'bid' if leg.is_short else 'ask'} for {label}", transient=True, inputs=inputs)
            if bid > 0 and ask > 0:
                mid = (bid + ask) / 2
                if mid >= MIN_MID_FOR_CHECK and (ask - bid) / mid > MAX_LEG_SPREAD_PCT:
                    return skip("WIDE_SPREAD", f"{label} spread {bid}/{ask} is wider than {MAX_LEG_SPREAD_PCT:.0%} of mid",
                                transient=True, inputs=inputs)
            fills.append({"action": "SELL" if leg.is_short else "BUY", "strike": float(leg.strike),
                          "option_type": leg.option_type, "entry_price": round(price, 2), "bid": bid, "ask": ask,
                          "ltp": float(q.get("lp") or 0)})

        credit = round(sum(f["entry_price"] if f["action"] == "SELL" else -f["entry_price"] for f in fills), 2)
        if credit < MIN_NET_CREDIT:
            return skip("LOW_CREDIT", f"Net credit {credit:.2f} at bid/ask is below the minimum {MIN_NET_CREDIT}",
                        inputs=inputs, legs=fills)
        width = max([abs(a["strike"] - b["strike"]) for a in fills if a["action"] == "SELL"
                     for b in fills if b["action"] == "BUY" and b["option_type"] == a["option_type"]] or [0.0])
        loss_per_lot = max(0.0, width - credit) * self.lot_size
        if self.risk_cap_pct and loss_per_lot > 0:
            cap_lots = int((self.initial_capital * self.risk_cap_pct / 100.0) // loss_per_lot)
            if cap_lots < 1:
                return skip("RISK_TOO_HIGH", f"One lot risks about {loss_per_lot:,.0f}, above the {self.risk_cap_pct:g}% account cap",
                            inputs=inputs, legs=fills)
            lots = min(lots, cap_lots)
        return {"decision": "ENTER", "code": "ENTER", "message": f"{name} {lots} lots, credit {credit:.2f} per unit",
                "blocks": blocks, "strategy": name, "expiry": expiry, "dte": dte, "lots": lots,
                "net_credit": credit, "legs": fills, "inputs": inputs, "transient": False}

    def preview(self, now: datetime) -> Dict[str, Any]:
        """What the trader would do right now, ignoring the schedule gates. Records nothing."""
        with self._lock:
            return _jsonable(self.plan_entry(now, enforce_schedule=False))

    def _try_entry(self, now: datetime) -> None:
        today, day = now.date(), now.date().isoformat()
        if self._kv(KV_SETTLED_DAY) == day:
            return
        t = now.time()
        if t < self.entry_from:
            return
        if t > self.entry_until:
            # The window closed while a transient problem kept blocking the entry: say so once and stop for today.
            transient = ("NO_QUOTES", "NO_LIQUIDITY", "WIDE_SPREAD", "DATA_LOADING", "STALE_DATA")
            if not self._has_event(day, "ENTER") and any(self._has_event(day, c) for c in transient):
                self._event(now, "SKIP", "GAVE_UP", "Entry window closed with the entry still blocked by a transient problem")
                self._kset(KV_SETTLED_DAY, day)
            return
        if self.paused_reason:
            if not self._has_event(day, "PAUSED_SKIP"):
                self._event(now, "SKIP", "PAUSED_SKIP", f"Entries are paused ({self.paused_reason})")
            self._kset(KV_SETTLED_DAY, day)
            return
        summary = self.ledger.summary(self.journal_id)
        if summary["account_dd_pct"] >= DD_PAUSE_PCT:
            self.pause(now, "DRAWDOWN", f"Drawdown {summary['account_dd_pct']}% reached the {DD_PAUSE_PCT:.0f}% pause rule")
            self._kset(KV_SETTLED_DAY, day)
            return

        plan = self.plan_entry(now, enforce_schedule=True)
        if plan["decision"] == "ENTER":
            if self.approval:
                self._create_suggestion(plan, now)
            else:
                self._open_position(plan, now)
            self._kset(KV_SETTLED_DAY, day)
            return
        code = plan["code"]
        if plan.get("transient"):
            if not self._has_event(day, code):
                self._event(now, "SKIP", code, plan["message"] + f" (will retry until {self.entry_until:%H:%M})", data=plan.get("inputs"))
            return
        self._event(now, "SKIP", code, plan["message"], data={"inputs": plan.get("inputs"), "legs": plan.get("legs")})
        self._kset(KV_SETTLED_DAY, day)

    def _open_position(self, plan: Dict[str, Any], now: datetime, note: str = "AUTO paper entry: shorts filled at bid, longs at ask") -> str:
        inputs, legs, lots = plan["inputs"], plan["legs"], plan["lots"]
        units = lots * self.lot_size
        widths = [abs(a["strike"] - b["strike"]) for a in legs if a["action"] == "SELL"
                  for b in legs if b["action"] == "BUY" and b["option_type"] == a["option_type"]]
        risk = max(0.0, (max(widths) if widths else 0.0) - plan["net_credit"]) * units
        trade = self.ledger.open_trade(self.journal_id, {
            "strategy": plan["strategy"], "entry_date": now.date().isoformat(),
            "entry_time_ist": now.strftime("%H:%M"), "expiry_date": plan["expiry"].isoformat(),
            "legs": [{k: f[k] for k in ("action", "strike", "option_type", "entry_price")} for f in legs],
            "lots": lots, "lot_size": self.lot_size, "entry_vix": inputs["vix"], "entry_spot": inputs["spot"],
            "regime": plan["strategy"], "capital_deployed": round(risk, 2),
            "notes": note})
        obj, strat = self._trade_obj(trade, inputs["spot"], inputs["vix"], plan["dte"], None)
        self._save_tracker(trade["trade_id"], build_tracker(obj))
        self._event(now, "ENTRY", "ENTER", f"Entered {plan['strategy']} {trade['trade_id']}: {lots} lots, credit "
                    f"{plan['net_credit']:.2f}/unit, expiry {plan['expiry']}", trade["trade_id"],
                    {"inputs": inputs, "legs": legs, "max_loss_rupees": round(risk, 2)})
        return trade["trade_id"]

    # ---------------------------------------------------------------- suggest-then-approve
    def _suggestion_expiry(self, now: datetime) -> datetime:
        if self.suggestion_minutes:
            return now + timedelta(minutes=self.suggestion_minutes)
        return datetime.combine(now.date(), self.entry_until, tzinfo=now.tzinfo)

    def _create_suggestion(self, plan: Dict[str, Any], now: datetime) -> Dict[str, Any]:
        units = plan["lots"] * self.lot_size
        legs = plan["legs"]
        widths = [abs(a["strike"] - b["strike"]) for a in legs if a["action"] == "SELL"
                  for b in legs if b["action"] == "BUY" and b["option_type"] == a["option_type"]]
        plan = dict(plan, max_loss_rupees=round(max(0.0, (max(widths) if widths else 0.0) - plan["net_credit"]) * units, 2),
                    max_profit_rupees=round(plan["net_credit"] * units, 2), units=units)
        expires = self._suggestion_expiry(now)
        sug = self.ledger.add_suggestion(self.journal_id, now.isoformat(timespec="seconds"),
                                         expires.isoformat(timespec="seconds"), _jsonable(plan))
        self._event(now, "SUGGEST", "SUGGESTED",
                    f"Suggested {plan['strategy']} {plan['lots']} lots, credit {plan['net_credit']:.2f}/unit, expiry {plan['expiry']}. "
                    f"Approve before {expires:%H:%M} IST", data={"suggestion_id": sug["id"], "legs": legs})
        if self.notify is not None:
            try:
                leg_txt = "; ".join(f"{l['action']} {int(l['strike'])}{l['option_type']} @ {l['entry_price']}" for l in legs)
                self.notify(f"[Nifty paper] {self.label} suggestion\n{plan['strategy'].replace('_', ' ')}, {plan['lots']} lots, expiry {plan['expiry']}\n"
                            f"{leg_txt}\nCredit {plan['net_credit']:.2f}/unit · max profit {plan['max_profit_rupees']:,.0f} · max loss {plan['max_loss_rupees']:,.0f}\n"
                            f"Approve in the dashboard (Suggestions tab) before {expires:%H:%M} IST. Nothing happens unless you approve.")
            except Exception:  # noqa: BLE001 - an alert problem must never block a suggestion
                pass
        return sug

    def expire_stale(self, now: datetime) -> None:
        for sug in self.ledger.list_suggestions(self.journal_id, "PENDING"):
            if now >= datetime.fromisoformat(sug["expires_at"]) and self.ledger.decide_suggestion(
                    sug["id"], "EXPIRED", now.isoformat(timespec="seconds"), note="not approved in time"):
                self._event(now, "INFO", "SUGGESTION_EXPIRED", f"Suggestion #{sug['id']} expired without a decision")

    def approve_suggestion(self, suggestion_id: int, now: datetime) -> Dict[str, Any]:
        """Open the paper position for a pending suggestion, at FRESH bid/ask prices. Refuses when the market has moved."""
        with self._lock:
            sug = self.ledger.get_suggestion(suggestion_id)
            if sug is None or sug["journal_id"] != self.journal_id:
                raise SuggestionError("Suggestion not found")
            if sug["status"] != "PENDING":
                raise SuggestionError(f"This suggestion was already {sug['status'].lower()}")
            if now >= datetime.fromisoformat(sug["expires_at"]):
                self.ledger.decide_suggestion(suggestion_id, "EXPIRED", now.isoformat(timespec="seconds"), note="not approved in time")
                raise SuggestionError("This suggestion has expired. A new one appears at the next entry check")
            closed = market_day_gate(now.date())
            if closed or not (EXIT_FROM <= now.time() <= EXIT_UNTIL):
                raise SuggestionError("The market is closed, so there are no live prices to fill at")
            self._ensure_journal()
            if self.ledger.list_trades(self.journal_id, "open"):
                raise SuggestionError("A paper position is already open on this track (one at a time)")
            fresh = self.plan_entry(now, enforce_schedule=False)
            if fresh["decision"] != "ENTER":
                raise SuggestionError(f"The market has moved and the trade is no longer valid: {fresh['message']}")
            old, new = sug["plan"], fresh
            sig = lambda p: sorted((l["action"], float(l["strike"]), l["option_type"]) for l in p["legs"])  # noqa: E731
            if sig(old) != sig(new):
                raise SuggestionError("The market has moved and the strikes would now be different. Wait for the next suggestion")
            drift = abs(new["net_credit"] - old["net_credit"]) / max(old["net_credit"], 1e-9)
            if drift > SUGGESTION_MAX_CREDIT_DRIFT:
                raise SuggestionError(f"The credit moved from {old['net_credit']:.2f} to {new['net_credit']:.2f} per unit "
                                      f"({drift:.0%}), more than the {SUGGESTION_MAX_CREDIT_DRIFT:.0%} allowed. Not filled")
            trade_id = self._open_position(new, now, note=f"APPROVED paper entry (suggestion #{suggestion_id}): shorts at bid, longs at ask")
            self.ledger.decide_suggestion(suggestion_id, "APPROVED", now.isoformat(timespec="seconds"), trade_id=trade_id,
                                          note=f"filled at credit {new['net_credit']:.2f} (suggested {old['net_credit']:.2f})")
            return _jsonable({"trade_id": trade_id, "net_credit": new["net_credit"], "suggested_credit": old["net_credit"],
                              "lots": new["lots"]})

    def reject_suggestion(self, suggestion_id: int, now: datetime) -> None:
        with self._lock:
            sug = self.ledger.get_suggestion(suggestion_id)
            if sug is None or sug["journal_id"] != self.journal_id:
                raise SuggestionError("Suggestion not found")
            if not self.ledger.decide_suggestion(suggestion_id, "REJECTED", now.isoformat(timespec="seconds"), note="rejected by user"):
                raise SuggestionError(f"This suggestion was already {sug['status'].lower()}")
            self._event(now, "INFO", "SUGGESTION_REJECTED", f"Suggestion #{suggestion_id} rejected")

    # ---------------------------------------------------------------- position objects for the repo's exit policy
    def _trade_obj(self, t: Dict[str, Any], spot: float, vix: float, dte: int,
                   marks: Optional[Dict[LegKey, float]]) -> Tuple[Trade, Any]:
        expiry = date.fromisoformat(t["expiry_date"])
        legs = [Leg(l["option_type"], float(l["strike"]), l["action"] == "SELL", float(l["entry_price"]),
                    float(l["entry_price"]), t["lots"], t["lot_size"]) for l in t["legs"]]
        obj = Trade(strategy_name=t["strategy"], entry_date=date.fromisoformat(t["entry_date"]), legs=legs,
                    entry_spot=float(t["entry_spot"] or spot), entry_vix=float(t["entry_vix"] or vix),
                    lots=t["lots"], lot_size=t["lot_size"])
        strat = _strategy_for(t["strategy"], t["lots"], t["lot_size"])
        try:
            strat.update_premiums(obj, spot, vix, max(dte, 1), RISK_FREE)    # model Greeks (the backtest used the same)
        except Exception:  # noqa: BLE001
            pass
        for leg in obj.legs:                                                   # then price from the market
            if marks is not None:
                leg.current_premium = marks[(expiry, leg.strike, leg.option_type)]
            else:
                leg.current_premium = leg.entry_premium
        return obj, strat

    def _save_tracker(self, trade_id: str, tracker: WeeklyExitTracker) -> None:
        self._kset(KV_TRACKER + trade_id, json.dumps(asdict(tracker)))

    def _load_tracker(self, trade_id: str, fallback: Trade) -> WeeklyExitTracker:
        raw = self._kget(KV_TRACKER + trade_id)
        try:
            return WeeklyExitTracker(**json.loads(raw)) if raw else build_tracker(fallback)
        except (TypeError, ValueError):
            return build_tracker(fallback)

    # ---------------------------------------------------------------- exits
    def _manage_exits(self, now: datetime) -> None:
        trades = self.ledger.list_trades(self.journal_id, "open")
        if not trades:
            return
        today = now.date()
        if market_day_gate(today) or not (EXIT_FROM <= now.time() <= EXIT_UNTIL):
            return          # off-hours quotes are stale (and the token is often being renewed): only manage in session
        live = [t for t in trades if date.fromisoformat(t["expiry_date"]) >= today]
        if not live:
            return
        keys: List[LegKey] = []
        for t in live:
            exp = date.fromisoformat(t["expiry_date"])
            keys += [(exp, float(l["strike"]), l["option_type"]) for l in t["legs"]]
        try:
            snap, quotes = self.feed.snapshot(), self.feed.leg_quotes(keys)
        except FeedError as exc:
            if "token" in str(exc) or "not connected" in str(exc):
                from api import autologin
                autologin.note_token_rejected()      # lets the scheduler log in again within minutes
            self._throttled_event(now, "ERROR", "NO_QUOTES",
                                  f"Cannot manage the open position: live quotes unavailable ({exc}). Exits are paused until quotes return.")
            return
        for t in live:
            self._record_pnl_tick(t, now, snap, quotes["legs"])
            self._evaluate_exit(t, now, snap, quotes["legs"])

    def _record_pnl_tick(self, t: Dict[str, Any], now: datetime, snap: Dict[str, float], q: Dict[LegKey, Dict[str, Any]]) -> None:
        """Keep one point a minute of the open trade's profit-if-closed, for the intraday chart. Never affects trading."""
        try:
            expiry = date.fromisoformat(t["expiry_date"])
            keys = [(expiry, float(l["strike"]), l["option_type"]) for l in t["legs"]]
            if any(k not in q for k in keys):
                return
            debit, _ = self._exit_fills(t, keys, q)
            pnl = (float(t["entry_credit"]) - debit) * t["lots"] * t["lot_size"]
            self.ledger.add_pnl_tick(self.journal_id, t["trade_id"], now.isoformat(timespec="seconds"), snap.get("spot"), snap.get("vix"), pnl)
        except Exception as exc:  # noqa: BLE001
            logger.warning("P&L tick not recorded: %s", exc.__class__.__name__)

    def _exit_decision(self, t: Dict[str, Any], now: datetime, snap: Dict[str, float], q: Dict[LegKey, Dict[str, Any]],
                       *, persist: bool) -> Dict[str, Any]:
        """The exit rules applied to live prices. persist=False (previews) leaves the stored tracker untouched."""
        today, expiry = now.date(), date.fromisoformat(t["expiry_date"])
        keys = [(expiry, float(l["strike"]), l["option_type"]) for l in t["legs"]]
        missing = [k for k in keys if k not in q]
        if missing:
            return {"missing": len(missing), "keys": keys}
        marks = {k: _mid(q[k]) for k in keys}
        dte = (expiry - today).days
        obj, _ = self._trade_obj(t, snap["spot"], snap["vix"], dte, marks)
        tracker = self._load_tracker(t["trade_id"], obj)
        update_tracker(tracker, obj, snap["spot"])
        if persist:
            self._save_tracker(t["trade_id"], tracker)
        equity = self.ledger.summary(self.journal_id)["account_equity"]
        held = trading_days_held(date.fromisoformat(t["entry_date"]), today)
        should_exit, reason = check_weekly_exit(
            config=WeeklyBacktestConfig(), trade=obj, tracker=tracker, spot=snap["spot"], vix=snap["vix"], dte=dte,
            entry_vix=float(t["entry_vix"] or snap["vix"]), current_equity=equity, holding_days=held)
        name = reason.name.lower() if reason is not None else ""
        if not should_exit and today == expiry and now.time() >= EXPIRY_BACKSTOP:
            should_exit, name = True, "expiry_backstop"
        return {"missing": 0, "keys": keys, "should_exit": should_exit, "reason": name, "dte": dte, "held": held}

    def _evaluate_exit(self, t: Dict[str, Any], now: datetime, snap: Dict[str, float], q: Dict[LegKey, Dict[str, Any]]) -> None:
        d = self._exit_decision(t, now, snap, q, persist=True)
        if d["missing"]:
            self._throttled_event(now, "ERROR", "NO_QUOTES", f"No live quote for {d['missing']} leg(s) of {t['trade_id']}")
            return
        if d["should_exit"]:
            self._close(t, now, snap, q, d["keys"], d["reason"])

    @staticmethod
    def _exit_fills(t: Dict[str, Any], keys: List[LegKey], q: Dict[LegKey, Dict[str, Any]]) -> Tuple[float, List[Dict[str, Any]]]:
        """Conservative paper close: shorts are bought back at the ask, longs sold at the bid."""
        sells = longs = 0.0
        legs_out = []
        for leg, k in zip(t["legs"], keys):
            quote = q[k]
            bid, ask, ltp = float(quote.get("bid") or 0), float(quote.get("ask") or 0), float(quote.get("lp") or 0)
            price = (ask if ask > 0 else ltp) if leg["action"] == "SELL" else (bid if bid > 0 else ltp)
            if leg["action"] == "SELL":
                sells += price
            else:
                longs += price
            legs_out.append({"action": leg["action"], "strike": leg["strike"], "option_type": leg["option_type"],
                             "exit_price": round(price, 2), "bid": bid, "ask": ask})
        return round(max(sells - longs, 0.0), 2), legs_out

    def _close(self, t: Dict[str, Any], now: datetime, snap: Dict[str, float], q: Dict[LegKey, Dict[str, Any]],
               keys: List[LegKey], reason: str) -> None:
        debit, legs_out = self._exit_fills(t, keys, q)
        self._finish(t, now, debit, reason, "closed at live bid/ask", {"legs": legs_out, "spot": snap["spot"], "vix": snap["vix"]},
                     exit_day=now.date(), exit_time=now.strftime("%H:%M"))

    def exit_preview(self, now: datetime) -> Dict[str, Any]:
        """What the exit rules would do to each open position right now, on live prices. Records and closes nothing."""
        with self._lock:
            today = now.date()
            trades = self.ledger.list_trades(self.journal_id, "open") if self._journal_exists() else []
            in_session = not market_day_gate(today) and EXIT_FROM <= now.time() <= EXIT_UNTIL
            out: Dict[str, Any] = {"ok": True, "in_session": in_session, "as_of": now.isoformat(timespec="seconds"),
                                   "auto_enabled": self.enabled, "trades": []}
            live = [t for t in trades if date.fromisoformat(t["expiry_date"]) >= today]
            for t in trades:
                if t not in live:
                    out["trades"].append({"trade_id": t["trade_id"], "decision": "SETTLE", "reason": "expired",
                                          "message": "Past expiry: it is settled at the Nifty close on the next tick."})
            if not live:
                return _jsonable(out)
            keys: List[LegKey] = []
            for t in live:
                exp = date.fromisoformat(t["expiry_date"])
                keys += [(exp, float(l["strike"]), l["option_type"]) for l in t["legs"]]
            try:
                snap, quotes = self.feed.snapshot(), self.feed.leg_quotes(keys)
            except FeedError as exc:
                out.update(ok=False, reason=f"Live quotes unavailable: {exc}")
                return _jsonable(out)
            out["spot"], out["vix"] = snap["spot"], snap["vix"]
            for t in live:
                d = self._exit_decision(t, now, snap, quotes["legs"], persist=False)
                if d["missing"]:
                    out["trades"].append({"trade_id": t["trade_id"], "decision": "UNKNOWN", "reason": "no_quotes",
                                          "message": f"No live quote for {d['missing']} leg(s)."})
                    continue
                debit, legs = self._exit_fills(t, d["keys"], quotes["legs"])
                units = t["lots"] * t["lot_size"]
                gross = round((t["entry_credit"] - debit) * units, 2)
                fees = fees_for(t["entry_credit"], len(t["legs"]), t["lots"], t["lot_size"])
                captured = round((t["entry_credit"] - debit) / t["entry_credit"] * 100, 1) if t["entry_credit"] else None
                out["trades"].append({
                    "trade_id": t["trade_id"], "strategy": t["strategy"], "expiry_date": t["expiry_date"], "dte": d["dte"],
                    "days_held": d["held"], "decision": "EXIT" if d["should_exit"] else "HOLD", "reason": d["reason"],
                    "entry_credit": t["entry_credit"], "exit_debit_est": debit, "pct_credit_captured": captured,
                    "gross_pnl_est": gross, "fees_est": fees, "net_pnl_est": round(gross - fees, 2), "legs": legs})
            return _jsonable(out)

    def _finish(self, t: Dict[str, Any], now: datetime, debit: float, reason: str, how: str, data: Dict[str, Any],
                exit_day: date, exit_time: str) -> None:
        fees = fees_for(t["entry_credit"], len(t["legs"]), t["lots"], t["lot_size"])
        closed = self.ledger.close_trade(self.journal_id, t["trade_id"], exit_debit=debit, exit_reason=reason,
                                         exit_date=exit_day.isoformat(), exit_time_ist=exit_time, brokerage=fees,
                                         notes=f"AUTO exit ({how})")
        self._kdel(KV_TRACKER + t["trade_id"])
        self._event(now, "EXIT", reason.upper(),
                    f"Closed {t['trade_id']} ({reason.replace('_', ' ')}): exit debit {debit:.2f} vs credit "
                    f"{t['entry_credit']:.2f}, net P&L {closed['net_pnl']:,.0f}", t["trade_id"],
                    {**data, "exit_debit": debit, "gross_pnl": closed["gross_pnl"], "net_pnl": closed["net_pnl"], "fees": fees})

    def _settle_expired(self, now: datetime) -> None:
        """Safety net: a position still open after its expiry is settled at the Nifty close on expiry day (intrinsic)."""
        for t in self.ledger.list_trades(self.journal_id, "open"):
            expiry = date.fromisoformat(t["expiry_date"])
            if expiry >= now.date():
                continue
            close = self.data.nifty_close_on(expiry)
            if close is None:
                self._throttled_event(now, "INFO", "WAITING_SETTLEMENT",
                                      f"{t['trade_id']} expired {expiry}; waiting for the Nifty close to settle it", minutes=720)
                continue
            sells = sum(intrinsic(l["option_type"], float(l["strike"]), close) for l in t["legs"] if l["action"] == "SELL")
            longs = sum(intrinsic(l["option_type"], float(l["strike"]), close) for l in t["legs"] if l["action"] == "BUY")
            self._finish(t, now, round(max(sells - longs, 0.0), 2), "expiry_settlement",
                         f"settled at intrinsic value, Nifty close {close:,.2f}", {"nifty_close": close},
                         exit_day=expiry, exit_time="15:30")

    # ---------------------------------------------------------------- daily log + status
    def _daily_log(self, now: datetime) -> None:
        today, day = now.date(), now.date().isoformat()
        if now.time() < DAILY_LOG_AT or not is_trading_day(today) or self._kv(KV_DAILY_LOG_DAY) == day:
            return
        s = self.ledger.summary(self.journal_id)
        try:
            vix = self.feed.snapshot()["vix"]
        except FeedError:
            row = self.data.latest_row()
            vix = float(row.get("vix")) if row is not None and not _isnan(row.get("vix")) else None
        events = [e for e in self.ledger.list_events(200, day, journal_id=self.journal_id) if e["kind"] in ("ENTRY", "EXIT", "SKIP", "ERROR")]
        note = "AUTO: " + ("; ".join(f"{e['kind']} {e['code']}" for e in reversed(events)) if events else "no activity")
        self.ledger.upsert_daily_log(self.journal_id, {
            "log_date": day, "account_equity": s["account_equity"], "cumulative_pnl": s["total_pnl"],
            "open_trades": s["open_trades"], "vix_close": vix, "regime": self.regime_fn(vix) if vix else "",
            "account_dd_pct": s["account_dd_pct"], "notes": note[:900]})
        self._kset(KV_DAILY_LOG_DAY, day)

    def status(self, now: datetime) -> Dict[str, Any]:
        exists = self._journal_exists()
        summary = self.ledger.summary(self.journal_id) if exists else None
        open_trades = self.ledger.list_trades(self.journal_id, "open") if exists else []
        return _jsonable({
            "enabled": self.enabled, "paused_reason": self.paused_reason, "lots": self.lots,
            "lot_size": self.lot_size, "journal_id": self.journal_id, "journal": summary,
            "mode": "approval" if self.approval else "auto", "label": self.label,
            "pending": next(iter(self.ledger.list_suggestions(self.journal_id, "PENDING")), None) if self.approval else None,
            "suggestions": self.ledger.list_suggestions(self.journal_id, limit=10) if self.approval else [],
            "open_trades": [{"trade_id": t["trade_id"], "strategy": t["strategy"], "expiry_date": t["expiry_date"],
                             "entry_date": t["entry_date"], "entry_credit": t["entry_credit"]} for t in open_trades],
            "consecutive_errors": int(self._kv(KV_ERRORS, "0") or 0),
            "last_tick": self._kv(KV_LAST_TICK, "") or None,
            "data_as_of": self.data.as_of(),
            "schedule": {**self.schedule_info, "exit_checks": "every minute 09:15-15:30 IST",
                         "daily_log": "16:30 IST", "dd_pause_pct": DD_PAUSE_PCT, "max_lots": MAX_LOTS},
            "paper_only": True,
        })


# ------------------------------------------------------------------------------------ scheduler
async def scheduler(app) -> None:
    from api.server import now_ist

    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            await run_in_threadpool(app.state.autotrader.tick_sync, now_ist())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("Auto trader scheduler error: %s", exc.__class__.__name__)
        for name, track in getattr(app.state, "sug_tracks", {}).items():      # each track is guarded on its own
            try:
                await run_in_threadpool(track.tick_sync, now_ist())
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error("Suggestion track %s scheduler error: %s", name, exc.__class__.__name__)
