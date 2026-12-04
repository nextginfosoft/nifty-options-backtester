"""Intraday P&L history, the what-if table and the daily Telegram summary. No network."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from api import digest, position, scenarios
from api.autotrader import AUTO_JOURNAL
from tests.test_position import IST, NOW, ledger_with_pcs

LEGS = [{"action": "SELL", "strike": 24000.0, "option_type": "PE"}, {"action": "BUY", "strike": 23800.0, "option_type": "PE"}]


def test_implied_vol_recovers_the_volatility_used_to_price():
    p = scenarios.bs_price(24300.0, 24000.0, 5 / 365, 0.15, "PE")
    assert scenarios.implied_vol(p, 24300.0, 24000.0, 5 / 365, "PE") == pytest.approx(0.15, abs=1e-3)
    assert scenarios.implied_vol(0.01, 24300.0, 24000.0, 5 / 365, "PE") is None      # no time value to fit


def test_whatif_expiry_column_is_exact_and_now_matches_the_mark_at_zero_move():
    spot, t = 24300.0, 5 / 365
    legs = [{**LEGS[0], "ltp": scenarios.bs_price(spot, 24000.0, t, 0.15, "PE")},
            {**LEGS[1], "ltp": scenarios.bs_price(spot, 23800.0, t, 0.16, "PE")}]
    credit = legs[0]["ltp"] - legs[1]["ltp"]
    r = scenarios.build(legs, credit, 975, spot, 5)
    rows = {x["move_pct"]: x for x in r["rows"]}
    assert rows[0.0]["pnl_now"] == pytest.approx(0, abs=2)                 # the model is calibrated to the live prices
    assert rows[1.0]["pnl_expiry"] == pytest.approx(credit * 975, abs=1)   # both legs worthless: keep the full credit
    assert rows[-3.0]["pnl_expiry"] == pytest.approx((credit - 200) * 975, abs=1)   # both in the money: full width lost
    assert rows[-1.0]["pnl_now"] < rows[0.0]["pnl_now"] < rows[1.0]["pnl_now"]
    assert r["theta_per_day"] > 0 and r["legs_fitted"] == 2
    assert scenarios.build(legs, credit, 975, spot, 0)["theta_per_day"] is None        # expiry day: nothing left to decay


def test_whatif_falls_back_when_a_leg_has_no_price():
    r = scenarios.build([{**LEGS[0]}, {**LEGS[1]}], 14.0, 975, 24300.0, 5, fallback_vol=0.14)
    assert r["legs_fitted"] == 0 and len(r["rows"]) == 7


def test_pnl_ticks_are_stored_and_summarised(tmp_path):
    lg, t = ledger_with_pcs(tmp_path)
    base = datetime(2026, 12, 1, 9, 16, tzinfo=IST)
    for i, pnl in enumerate([0, 1500, 4200, -900, 2500]):
        lg.add_pnl_tick(AUTO_JOURNAL, t["trade_id"], (base + timedelta(minutes=i)).isoformat(timespec="seconds"), 24300 + i, 14.0, pnl)
    lg.add_pnl_tick(AUTO_JOURNAL, t["trade_id"], (base + timedelta(minutes=4)).isoformat(timespec="seconds"), 24304, 14.0, 2600)   # same minute: replaced
    h = position.history(lg, t["trade_id"])
    s = h["stats"]
    assert s["count"] == 5 and s["best"]["pnl"] == 4200 and s["worst"]["pnl"] == -900 and s["now"] == 2600
    assert s["days"] == ["2026-12-01"] and h["points"][-1]["pnl"] == 2600
    assert position.history(lg, "NOPE") == {"points": [], "stats": None}


def test_the_autotrader_records_a_tick_each_minute_it_manages_exits(tmp_path):
    from tests.test_autotrader import FakeData, FakeFeed, ist, make_settings, TUE
    from api.app import create_app
    from api import auth
    from fastapi.testclient import TestClient
    auth.reset_lockouts()
    app = create_app(make_settings(tmp_path), load_market=False)
    at = app.state.autotrader
    at.feed, at.data = FakeFeed(), FakeData()
    lg = app.state.ledger
    lg.create_journal(AUTO_JOURNAL, "Auto", 2_500_000)
    t = lg.open_trade(AUTO_JOURNAL, {"strategy": "weekly_pcs", "entry_date": "2026-11-16", "expiry_date": "2026-11-24",
                                      "legs": [{"action": "SELL", "strike": 24000, "option_type": "PE", "entry_price": 40},
                                               {"action": "BUY", "strike": 23800, "option_type": "PE", "entry_price": 26}],
                                      "lots": 1, "lot_size": 65})
    at._manage_exits(ist(*TUE, 10, 0))
    ticks = lg.list_pnl_ticks(AUTO_JOURNAL, t["trade_id"])
    assert len(ticks) == 1                                                  # one point recorded for the minute


# ------------------------------------------------------------------ daily summary
class N:
    def __init__(self, ok=True, configured=True):
        self.ok, self.configured, self.sent = ok, configured, []

    def send(self, text):
        self.sent.append(text)
        return self.ok, "HTTP 200" if self.ok else "URLError"


def stub(lg):
    return SimpleNamespace(ledger=lg, _journal_exists=lambda: True)


def snap_for(t):
    return {"quotes": {"ok": True}, "trades": [{
        "trade_id": t["trade_id"], "strategy": "weekly_pcs", "lots": 15, "dte": 4,
        "capital": {"used": 195500.0, "source": "zerodha", "pct_of_account": 7.8},
        "pnl": {"net_if_closed": 5238.0, "pct_of_credit": 42.9, "pct_of_margin": 2.68},
        "nearest_rule": {"name": "Profit target", "remaining_pct": 32.1}}]}


def test_indian_rupee_format_and_next_entry_check():
    assert digest.inr(195500) == "₹1,95,500" and digest.inr(-1234567) == "-₹12,34,567" and digest.inr(None) == "n/a"
    thu = datetime(2026, 12, 3, 16, 35, tzinfo=IST)
    assert digest.next_entry_check(thu).startswith("Mon 07 Dec")
    mon_early = datetime(2026, 12, 7, 9, 0, tzinfo=IST)
    assert digest.next_entry_check(mon_early).startswith("today")
    assert digest.next_entry_check(datetime(2026, 12, 7, 14, 0, tzinfo=IST)).startswith("Tue 08 Dec")


def test_summary_text_covers_the_day_the_open_trade_and_the_account(tmp_path):
    lg, t = ledger_with_pcs(tmp_path)
    day = "2026-12-03"
    lg.add_event(f"{day}T11:10:00", "SKIP", "VIX_TOO_HIGH", "VIX 31 is above the limit")
    lg.add_pnl_tick(AUTO_JOURNAL, t["trade_id"], f"{day}T11:00:00", 24300, 14, -500)
    lg.add_pnl_tick(AUTO_JOURNAL, t["trade_id"], f"{day}T14:00:00", 24400, 14, 6200)
    now = datetime(2026, 12, 3, 16, 35, tzinfo=IST)
    text = digest.build(stub(lg), now, snap_for(t))
    assert "Daily summary, Thu 03 Dec" in text and "No trade today. VIX 31 is above the limit" in text
    assert "Profit if closed now: +₹5,238 (+42.9% of credit, +2.68% on capital used)" in text
    assert "Capital used: ₹1,95,500 (7.8% of account)" in text and "Closest exit rule: profit target, 32 points away" in text
    assert "Today's range: low -₹500, high +₹6,200" in text and "Account: ₹25,00,000" in text
    assert "Next entry check: Mon 07 Dec" in text and len(text) < 3800


def test_summary_reports_a_closed_trade_and_missing_live_prices(tmp_path):
    lg, t = ledger_with_pcs(tmp_path)
    lg.close_trade(AUTO_JOURNAL, t["trade_id"], exit_debit=8, exit_reason="profit_target", exit_date="2026-12-03", brokerage=400)
    now = datetime(2026, 12, 3, 16, 35, tzinfo=IST)
    text = digest.build(stub(lg), now, None)
    assert "Closed AUTO-001 (profit target): +" in text and "Realised today: +" in text and "Open position: none" in text
    lg2, _ = ledger_with_pcs(tmp_path / "b")
    assert "live details are unavailable (Kite is not connected)" in digest.build(stub(lg2), now, None, "Kite is not connected")


def test_send_now_marks_the_day_only_when_scheduled_and_records_failures(tmp_path, monkeypatch):
    lg, t = ledger_with_pcs(tmp_path)
    monkeypatch.setattr(position, "snapshot", lambda at, now: snap_for(t))
    now = datetime(2026, 12, 3, 16, 35, tzinfo=IST)
    n = N()
    ok, detail, text = digest.send_now(stub(lg), n, now)
    assert ok and n.sent == [text] and lg.kv_get(digest.KV_LAST_DAY) == "2026-12-03"
    lg.kv_delete(digest.KV_LAST_DAY)
    digest.send_now(stub(lg), n, now, mark_sent=False)
    assert lg.kv_get(digest.KV_LAST_DAY) is None                           # "Send now" does not use up the scheduled one
    bad = N(ok=False)
    ok, detail, _ = digest.send_now(stub(lg), bad, now)
    assert ok is False and lg.kv_get(digest.KV_ERROR) == "URLError"
    monkeypatch.setattr(position, "snapshot", lambda at, now: (_ for _ in ()).throw(RuntimeError("kite")))
    assert digest.send_now(stub(lg), N(), now)[0] is True                  # a broken live view never stops the summary


def test_summary_switch_and_endpoints(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from api import auth
    from api.app import create_app
    from tests.test_autotrader import make_settings
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    auth.reset_lockouts()
    H = {"X-Requested-With": "dashboard"}
    with TestClient(create_app(make_settings(tmp_path), load_market=False)) as c:
        assert c.get("/api/auto/digest").status_code == 401
        assert c.post("/api/auth/login", json={"password": "pw-123456"}).status_code == 200
        assert c.get("/api/auto/digest").json()["enabled"] is True
        assert c.put("/api/auto/digest", json={"enabled": False}, headers=H).json()["enabled"] is False
        r = c.post("/api/auto/digest/send", headers=H).json()
        assert r["ok"] is False and "not set up" in r["detail"] and "Daily summary" in r["text"]
        assert c.get("/api/auto/position/history", params={"trade_id": "X-1"}).json() == {"points": [], "stats": None}
