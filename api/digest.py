"""The daily Telegram summary: one message after the close saying how the day went and where things stand.

Sent at 16:35 IST on trading days (after the 16:30 daily log), once a day, only when Telegram is set up and the summary is
switched on. It reads the ledger and, if Kite answers, the live position; if Kite is down it says so instead of guessing.
It sends text only and never places or changes anything.
"""

from __future__ import annotations

import logging
import time as _time
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

from api import position
from api.autotrader import AUTO_JOURNAL
from data.expiry_calendar import is_trading_day

logger = logging.getLogger(__name__)

SEND_AT = time(16, 35)
RETRY_SECONDS = 30 * 60
MAX_TRIES_PER_DAY = 4
CHECK_SECONDS = 60
KV_ENABLED, KV_LAST_DAY, KV_ERROR = "digest.enabled", "digest.last_day", "digest.last_error"


def inr(n: Optional[float]) -> str:
    if n is None:
        return "n/a"
    sign = "-" if n < 0 else ""
    s = str(abs(int(round(n))))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts + [tail])
    return f"{sign}₹{s}"


def signed(n: Optional[float]) -> str:
    return "n/a" if n is None else (("+" if n > 0 else "") + inr(n))


def _pct(n: Optional[float], d: int) -> str:
    return "n/a" if n is None else f"{n:+.{d}f}%"


def next_entry_check(now: datetime) -> str:
    """Next Monday or Tuesday trading day for the 11:05 to 12:55 IST entry check."""
    today = now.date()
    for i in range(0, 12):
        d = today + timedelta(days=i)
        if d.weekday() in (0, 1) and is_trading_day(d):
            if i == 0 and now.time() >= time(12, 55):
                continue
            when = "today" if i == 0 else d.strftime("%a %d %b")
            return f"{when}, 11:05 to 12:55 IST"
    return "no Monday or Tuesday trading day found in the next 12 days"


def build(autotrader: Any, now: datetime, snap: Optional[Dict[str, Any]] = None, snap_error: Optional[str] = None) -> str:
    ledger = autotrader.ledger
    day = now.date().isoformat()
    exists = autotrader._journal_exists()
    events = [e for e in ledger.list_events(300, day) if e["kind"] in ("ENTRY", "EXIT", "SKIP", "ERROR")] if exists else []
    closed_today = [t for t in ledger.list_trades(AUTO_JOURNAL, "closed") if t.get("exit_date") == day] if exists else []
    lines: List[str] = [f"[Nifty paper] Daily summary, {now:%a %d %b}"]

    entries = [e for e in events if e["kind"] == "ENTRY"]
    exits = [e for e in events if e["kind"] == "EXIT"]
    skips = [e for e in events if e["kind"] == "SKIP"]
    errors = [e for e in events if e["kind"] == "ERROR"]
    lines.append("")
    lines.append("Today")
    for e in reversed(entries):
        lines.append(f"- Entered: {e['message'][:220]}")
    for t in closed_today:
        lines.append(f"- Closed {t['trade_id']} ({(t.get('exit_reason') or '').replace('_', ' ')}): {signed(t['net_pnl'])} after fees")
    if not entries and not closed_today:
        lines.append(f"- No trade today. {skips[0]['message'][:200]}" if skips else "- No entry or exit today.")
    if closed_today:
        lines.append(f"- Realised today: {signed(sum(float(t['net_pnl'] or 0) for t in closed_today))}")
    if errors:
        lines.append(f"- Problems logged: {len(errors)} (latest: {errors[0]['message'][:120]})")

    lines.append("")
    if snap and snap.get("trades"):
        lines.append("Open position")
        for v in snap["trades"]:
            p = v.get("pnl")
            cap = v["capital"]
            lines.append(f"- {v['trade_id']} {v['strategy'].replace('_', ' ')}, {v['lots']} lots, {v['dte']} day(s) to expiry")
            if p:
                lines.append(f"  Profit if closed now: {signed(p['net_if_closed'])} "
                             f"({_pct(p.get('pct_of_credit'), 1)} of credit, {_pct(p.get('pct_of_margin'), 2)} on capital used)")
            else:
                lines.append("  Profit: not available (no live prices)")
            lines.append(f"  Capital used: {inr(cap['used'])}" + (f" ({cap['pct_of_account']:.1f}% of account)" if cap.get("pct_of_account") is not None else "")
                         + ("" if cap["source"] == "zerodha" else " (maximum loss; Zerodha estimate unavailable)"))
            if v.get("nearest_rule"):
                r = v["nearest_rule"]
                lines.append(f"  Closest exit rule: {r['name'].lower()}, {max(r.get('remaining_pct') or 0, 0):.0f} points away")
            rng = intraday_range(ledger, v["trade_id"], day)
            if rng:
                lines.append(f"  Today's range: low {signed(rng[0])}, high {signed(rng[1])}")
    elif exists and ledger.list_trades(AUTO_JOURNAL, "open"):
        lines.append("Open position: yes, but live details are unavailable" + (f" ({snap_error})" if snap_error else "") + ".")
    else:
        lines.append("Open position: none")

    if exists:
        s = ledger.summary(AUTO_JOURNAL)
        lines.append("")
        lines.append(f"Account: {inr(s['account_equity'])} · total P&L {signed(s['total_pnl'])} · {s['closed_trades']} closed trade(s)"
                     f" · drawdown {s['account_dd_pct']}%")
    lines.append("")
    lines.append(f"Next entry check: {next_entry_check(now)}")
    return "\n".join(lines)[:3800]


def intraday_range(ledger: Any, trade_id: str, day: str) -> Optional[Tuple[float, float]]:
    ticks = [t["pnl"] for t in ledger.list_pnl_ticks(AUTO_JOURNAL, trade_id) if t["at"].startswith(day)]
    return (min(ticks), max(ticks)) if ticks else None


def enabled(ledger: Any) -> bool:
    return (ledger.kv_get(KV_ENABLED, "1") or "1") != "0"


def status(ledger: Any, notifier: Any) -> Dict[str, Any]:
    return {"enabled": enabled(ledger), "configured": notifier.configured, "send_at": "16:35 IST on trading days",
            "last_sent_day": ledger.kv_get(KV_LAST_DAY, "") or None, "last_error": ledger.kv_get(KV_ERROR, "") or None}


def send_now(autotrader: Any, notifier: Any, now: datetime, *, mark_sent: bool = True) -> Tuple[bool, str, str]:
    """Build and send the summary (blocking). Returns (ok, detail, text)."""
    snap: Optional[Dict[str, Any]] = None
    err: Optional[str] = None
    try:
        snap = position.snapshot(autotrader, now)
        if not snap.get("quotes", {}).get("ok", True):
            err = snap["quotes"].get("reason")
    except Exception as exc:  # noqa: BLE001 - the summary must go out even if the live view fails
        err = exc.__class__.__name__
    text = build(autotrader, now, snap, err)
    ok, detail = notifier.send(text)
    ledger = autotrader.ledger
    if ok:
        if mark_sent:
            ledger.kv_set(KV_LAST_DAY, now.date().isoformat())
        ledger.kv_set(KV_ERROR, "")
    else:
        ledger.kv_set(KV_ERROR, detail)
    return ok, detail, text


async def scheduler(app) -> None:
    import asyncio

    from starlette.concurrency import run_in_threadpool

    from api.server import now_ist

    tries: Dict[str, int] = {}
    last_try = 0.0
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        try:
            now = now_ist()
            at, notifier = app.state.autotrader, app.state.notifier
            day = now.date().isoformat()
            if (now.time() < SEND_AT or not is_trading_day(now.date()) or not enabled(at.ledger) or not notifier.configured
                    or at.ledger.kv_get(KV_LAST_DAY, "") == day or tries.get(day, 0) >= MAX_TRIES_PER_DAY
                    or _time.monotonic() - last_try < RETRY_SECONDS and tries.get(day, 0) > 0):
                continue
            tries[day] = tries.get(day, 0) + 1
            last_try = _time.monotonic()
            ok, detail, _ = await run_in_threadpool(send_now, at, notifier, now)
            logger.info("Daily summary: ok=%s %s", ok, "" if ok else detail)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("Daily summary scheduler error: %s", exc.__class__.__name__)
