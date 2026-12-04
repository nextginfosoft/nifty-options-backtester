"""The live position view: capital used, profit in several terms, risk, and how close each exit rule is.

Capital used is Zerodha's own margin estimate for the exact legs (read-only margin calculator), cached for a few
minutes. If Kite cannot answer, it falls back to the trade's maximum possible loss and says so, so the card never
shows a made-up number. Nothing here places or changes an order.
"""

from __future__ import annotations

import time
from datetime import date
from typing import Any, Dict, List, Optional

from api import live_pnl, scenarios
from api.autotrader import AUTO_JOURNAL, FeedError, fees_for, trading_days_held
from config import WeeklyBacktestConfig

MARGIN_TTL_SECONDS = 600
_margin_cache: Dict[str, Dict[str, Any]] = {}


def max_risk(t: Dict[str, Any]) -> float:
    """Most this trade can lose, in rupees (spread width minus credit, times units); the auto trader stores it."""
    stored = float(t.get("capital_deployed") or 0)
    if stored > 0:
        return round(stored, 2)
    units = int(t["lots"]) * int(t["lot_size"])
    widths = [abs(a["strike"] - b["strike"]) for a in t["legs"] if a["action"] == "SELL"
              for b in t["legs"] if b["action"] == "BUY" and b["option_type"] == a["option_type"]]
    return round(max(0.0, (max(widths) if widths else 0.0) - float(t["entry_credit"])) * units, 2)


def margin_for(feed: Any, t: Dict[str, Any], *, now: Optional[float] = None) -> Dict[str, Any]:
    """{'used', 'source': 'zerodha'|'max_risk', 'note'}."""
    now = time.time() if now is None else now
    key = f"{t['trade_id']}:{t['lots']}"
    hit = _margin_cache.get(key)
    if hit and now - hit["at"] < MARGIN_TTL_SECONDS:
        return hit["value"]
    units = int(t["lots"]) * int(t["lot_size"])
    expiry = date.fromisoformat(t["expiry_date"])
    note: Optional[str] = None
    value: Optional[Dict[str, Any]] = None
    fn = getattr(feed, "margin_estimate", None)
    if fn is None:
        note = "Zerodha margin estimate is not available"
    else:
        try:
            legs = [(expiry, float(l["strike"]), l["option_type"], l["action"]) for l in t["legs"]]
            value = {"used": round(float(fn(legs, units)), 2), "source": "zerodha", "note": None}
        except FeedError as exc:
            note = f"Zerodha margin estimate unavailable ({exc})"
        except Exception as exc:  # noqa: BLE001 - never break the card over the margin call
            note = f"Zerodha margin estimate unavailable ({exc.__class__.__name__})"
    if value is None:
        value = {"used": max_risk(t), "source": "max_risk", "note": note}
    if value["source"] == "zerodha":
        _margin_cache[key] = {"at": now, "value": value}     # a fallback is not cached: try Zerodha again next time
    return value


def _rules(t: Dict[str, Any], captured: Optional[float], held: int, dte: int) -> Dict[str, Any]:
    cfg = WeeklyBacktestConfig()
    is_ic = t["strategy"].endswith("_ic") or "iron" in t["strategy"]
    rules: List[Dict[str, Any]] = []
    if captured is not None:
        if not is_ic:
            rules.append({"name": "Profit target", "kind": "profit", "threshold_pct": cfg.engine_a_profit_target_pct,
                          "remaining_pct": round(cfg.engine_a_profit_target_pct - captured, 1)})
        rules.append({"name": "Stop loss", "kind": "loss", "threshold_pct": -cfg.stop_loss_pct,
                      "remaining_pct": round(captured + cfg.stop_loss_pct, 1)})
    if is_ic:
        rules.append({"name": "Maximum hold", "kind": "time", "limit_sessions": cfg.engine_b_max_hold_days,
                      "remaining_sessions": max(cfg.engine_b_max_hold_days - held, 0)})
    rules.append({"name": "Expiry exit", "kind": "time", "dte": dte})
    money = [r for r in rules if "remaining_pct" in r]
    nearest = min(money, key=lambda r: r["remaining_pct"]) if money else None
    return {"rules": rules, "nearest": nearest,
            "target_pct": None if is_ic else cfg.engine_a_profit_target_pct, "stop_pct": cfg.stop_loss_pct}


def view(t: Dict[str, Any], live: Optional[Dict[str, Any]], margin: Dict[str, Any], account_equity: float,
         today: date, spot: Optional[float] = None) -> Dict[str, Any]:
    units = int(t["lots"]) * int(t["lot_size"])
    credit = float(t["entry_credit"])
    credit_total = round(credit * units, 2)
    fees = fees_for(credit, len(t["legs"]), t["lots"], t["lot_size"])
    expiry = date.fromisoformat(t["expiry_date"])
    dte = (expiry - today).days
    held = trading_days_held(date.fromisoformat(t["entry_date"]), today)
    used = float(margin["used"])
    out: Dict[str, Any] = {
        "trade_id": t["trade_id"], "strategy": t["strategy"], "lots": t["lots"], "units": units,
        "entry_date": t["entry_date"], "entry_time_ist": t.get("entry_time_ist") or None, "expiry_date": t["expiry_date"],
        "dte": dte, "days_held": held, "legs": t["legs"], "entry_credit": credit, "entry_spot": t.get("entry_spot"),
        "entry_vix": t.get("entry_vix"),
        "max_profit": credit_total, "max_loss": max_risk(t), "fees_est": fees,
        "capital": {"used": used, "source": margin["source"], "note": margin.get("note"),
                    "pct_of_account": round(used / account_equity * 100, 2) if account_equity else None},
        "pnl": None,
    }
    captured: Optional[float] = None
    if live and live.get("ok"):
        gross, mark = float(live["unrealized_exit"]), float(live["unrealized_mark"])
        net = round(gross - fees, 2)
        captured = live.get("pct_credit_captured")
        out["pnl"] = {"gross_if_closed": gross, "fees_est": fees, "net_if_closed": net, "mark": mark,
                      "pct_of_credit": captured,
                      "pct_of_margin": round(net / used * 100, 2) if used else None,
                      "pct_of_account": round(net / account_equity * 100, 2) if account_equity else None}
    out["whatif"] = None
    if live and live.get("ok") and spot:
        try:
            ev = t.get("entry_vix")
            out["whatif"] = scenarios.build(live["legs"], credit, units, float(spot), max(dte, 0), float(ev) / 100 if ev else None)
        except Exception:  # noqa: BLE001 - the table is a nicety; never break the card over it
            out["whatif"] = None
    r = _rules(t, captured, held, dte)
    out.update(rules=r["rules"], nearest_rule=r["nearest"],
               gauge={"stop": round(-credit_total * r["stop_pct"] / 100, 2),
                      "target": None if r["target_pct"] is None else round(credit_total * r["target_pct"] / 100, 2),
                      "max_profit": credit_total,
                      "now": None if out["pnl"] is None else out["pnl"]["gross_if_closed"]})
    return out


def snapshot(autotrader: Any, now: Any) -> Dict[str, Any]:
    """Blocking (network): everything the Live position card shows for the open auto trades."""
    ledger = autotrader.ledger
    trades = ledger.list_trades(AUTO_JOURNAL, "open") if autotrader._journal_exists() else []
    out: Dict[str, Any] = {"ok": True, "as_of": now.isoformat(timespec="seconds"), "trades": [], "quotes": {"ok": True}}
    if not trades:
        return out
    summary = ledger.summary(AUTO_JOURNAL)
    equity = float(summary["account_equity"])
    data: Optional[Dict[str, Any]] = None
    try:
        data = live_pnl.fetch_quotes(trades)
        out["spot"] = data.get("spot")
    except live_pnl.LiveUnavailable as exc:
        out["quotes"] = {"ok": False, "reason": str(exc)}
    total_used = 0.0
    for t in trades:
        live = live_pnl.evaluate_trade(t, data["legs"], data["spot"], now.date()) if data else None
        margin = margin_for(autotrader.feed, t)
        total_used += float(margin["used"])
        out["trades"].append(view(t, live, margin, equity, now.date(), data.get("spot") if data else None))
    out["account"] = {"equity": equity, "initial_capital": float(summary["initial_capital"]),
                      "capital_used": round(total_used, 2), "capital_free": round(equity - total_used, 2),
                      "pct_used": round(total_used / equity * 100, 2) if equity else None}
    return out


MAX_POINTS = 480


def history(ledger: Any, trade_id: str) -> Dict[str, Any]:
    """The trade's profit-if-closed through time (one point a minute while the market was open), thinned for drawing."""
    ticks = ledger.list_pnl_ticks(AUTO_JOURNAL, trade_id)
    if not ticks:
        return {"points": [], "stats": None}
    best = max(ticks, key=lambda x: x["pnl"])
    worst = min(ticks, key=lambda x: x["pnl"])
    keep = set(range(0, len(ticks), max(len(ticks) // MAX_POINTS, 1)))
    keep |= {len(ticks) - 1, ticks.index(best), ticks.index(worst)}
    points = [{"at": ticks[i]["at"], "pnl": ticks[i]["pnl"], "spot": ticks[i]["spot"]} for i in sorted(keep)]
    days = sorted({x["at"][:10] for x in ticks})
    return {"points": points,
            "stats": {"count": len(ticks), "first_at": ticks[0]["at"], "last_at": ticks[-1]["at"], "days": days,
                      "best": {"pnl": best["pnl"], "at": best["at"]}, "worst": {"pnl": worst["pnl"], "at": worst["at"]},
                      "now": ticks[-1]["pnl"]}}
