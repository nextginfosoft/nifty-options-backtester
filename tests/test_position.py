"""Live position card data: capital used (Zerodha estimate with a max-risk fallback), profit in several terms, rules. No network."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from api import live_pnl, position
from api.autotrader import AUTO_JOURNAL, FeedError
from api.ledger import Ledger

IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime(2026, 11, 26, 11, 30, tzinfo=IST)


@pytest.fixture(autouse=True)
def _clear_cache():
    position._margin_cache.clear()


def ledger_with_pcs(tmp_path, lots=15):
    lg = Ledger(tmp_path / "l.db")
    lg.create_journal(AUTO_JOURNAL, "Auto", 2_500_000)
    t = lg.open_trade(AUTO_JOURNAL, {
        "strategy": "weekly_pcs", "entry_date": "2026-11-24", "entry_time_ist": "11:10", "expiry_date": "2026-12-01",
        "legs": [{"action": "SELL", "strike": 24000, "option_type": "PE", "entry_price": 42.0},
                 {"action": "BUY", "strike": 23800, "option_type": "PE", "entry_price": 28.0}],
        "lots": lots, "lot_size": 65, "entry_vix": 14.0, "entry_spot": 24400.0, "capital_deployed": (200 - 14.0) * lots * 65})
    return lg, t


class Feed:
    def __init__(self, margin=None, error=None):
        self.margin, self.error, self.calls = margin, error, 0

    def margin_estimate(self, legs, quantity):
        self.calls += 1
        if self.error:
            raise self.error
        return self.margin


def test_max_risk_is_width_minus_credit_times_units(tmp_path):
    _, t = ledger_with_pcs(tmp_path)
    assert position.max_risk(t) == pytest.approx(186.0 * 975)
    assert position.max_risk({**t, "capital_deployed": 0}) == pytest.approx(186.0 * 975)


def test_capital_used_is_zerodhas_estimate_and_cached(tmp_path):
    _, t = ledger_with_pcs(tmp_path)
    f = Feed(margin=195_500.0)
    m = position.margin_for(f, t, now=1000.0)
    assert m == {"used": 195_500.0, "source": "zerodha", "note": None}
    position.margin_for(f, t, now=1000.0 + 60)
    assert f.calls == 1                                                    # cached for a few minutes
    position.margin_for(f, t, now=1000.0 + position.MARGIN_TTL_SECONDS + 1)
    assert f.calls == 2


def test_capital_falls_back_to_max_risk_and_says_why_and_retries(tmp_path):
    _, t = ledger_with_pcs(tmp_path)
    f = Feed(error=FeedError("Kite token expired"))
    m = position.margin_for(f, t, now=1.0)
    assert m["source"] == "max_risk" and m["used"] == pytest.approx(186.0 * 975) and "token expired" in m["note"]
    position.margin_for(f, t, now=2.0)
    assert f.calls == 2                                                    # a fallback is not cached
    assert position.margin_for(object(), t)["source"] == "max_risk"        # a feed with no margin support
    assert position.margin_for(Feed(error=RuntimeError("boom")), t)["note"].endswith("(RuntimeError)")


def quotes_for(t, ask_short=22.0, bid_long=14.0):
    exp = date.fromisoformat(t["expiry_date"])
    return {"spot": 24310.0, "legs": {(exp, 24000.0, "PE"): {"lp": 21.0, "bid": 20.0, "ask": ask_short},
                                      (exp, 23800.0, "PE"): {"lp": 15.0, "bid": bid_long, "ask": 16.0}}}


def test_view_profit_in_several_terms_and_rule_distances(tmp_path):
    _, t = ledger_with_pcs(tmp_path)
    data = quotes_for(t)
    live = live_pnl.evaluate_trade(t, data["legs"], data["spot"], NOW.date())
    v = position.view(t, live, {"used": 195_500.0, "source": "zerodha", "note": None}, 2_500_000.0, NOW.date())
    # exit debit = 22 - 14 = 8, credit = 14, so 6 per unit on 975 units
    assert v["pnl"]["gross_if_closed"] == pytest.approx(6 * 975)
    assert v["pnl"]["net_if_closed"] == pytest.approx(6 * 975 - v["fees_est"])
    assert v["pnl"]["pct_of_credit"] == pytest.approx(42.9, abs=0.1)
    assert v["pnl"]["pct_of_margin"] == pytest.approx(v["pnl"]["net_if_closed"] / 195_500 * 100, abs=0.01)
    assert v["pnl"]["pct_of_account"] == pytest.approx(v["pnl"]["net_if_closed"] / 2_500_000 * 100, abs=0.01)
    assert v["max_profit"] == pytest.approx(14 * 975) and v["max_loss"] == pytest.approx(186 * 975)
    assert v["capital"]["pct_of_account"] == pytest.approx(7.82, abs=0.01)
    assert v["dte"] == 5 and v["days_held"] == 2
    g = v["gauge"]
    assert g["stop"] == pytest.approx(-14 * 975) and g["target"] == pytest.approx(14 * 975 * 0.75) and g["now"] == pytest.approx(5850)
    rules = {r["name"]: r for r in v["rules"]}
    assert rules["Profit target"]["remaining_pct"] == pytest.approx(75 - 42.9, abs=0.1)
    assert rules["Stop loss"]["remaining_pct"] == pytest.approx(142.9, abs=0.1)
    assert v["nearest_rule"]["name"] == "Profit target"


def test_view_without_quotes_still_shows_capital_and_risk(tmp_path):
    _, t = ledger_with_pcs(tmp_path)
    v = position.view(t, None, {"used": 181_350.0, "source": "max_risk", "note": "x"}, 2_500_000.0, NOW.date())
    assert v["pnl"] is None and v["gauge"]["now"] is None and v["capital"]["used"] == 181_350.0
    assert v["max_loss"] > 0 and v["nearest_rule"] is None


def test_iron_condor_has_no_profit_target_but_a_hold_limit(tmp_path):
    lg = Ledger(tmp_path / "ic.db")
    lg.create_journal(AUTO_JOURNAL, "Auto", 2_500_000)
    t = lg.open_trade(AUTO_JOURNAL, {
        "strategy": "weekly_ic", "entry_date": "2026-11-24", "expiry_date": "2026-12-01", "lots": 10, "lot_size": 65,
        "legs": [{"action": "SELL", "strike": 24000, "option_type": "PE", "entry_price": 40.0},
                 {"action": "BUY", "strike": 23800, "option_type": "PE", "entry_price": 26.0},
                 {"action": "SELL", "strike": 24800, "option_type": "CE", "entry_price": 38.0},
                 {"action": "BUY", "strike": 25000, "option_type": "CE", "entry_price": 24.0}]})
    v = position.view(t, None, {"used": 100_000.0, "source": "max_risk", "note": None}, 2_500_000.0, NOW.date())
    assert v["gauge"]["target"] is None
    names = [r["name"] for r in v["rules"]]
    assert "Profit target" not in names and "Maximum hold" in names


def test_snapshot_end_to_end_and_when_kite_is_down(tmp_path, monkeypatch):
    lg, t = ledger_with_pcs(tmp_path)
    at = SimpleNamespace(ledger=lg, feed=Feed(margin=195_500.0), _journal_exists=lambda: True)
    monkeypatch.setattr(live_pnl, "fetch_quotes", lambda trades: quotes_for(trades[0]))
    s = position.snapshot(at, NOW)
    assert s["ok"] and s["quotes"]["ok"] and s["spot"] == 24310.0 and len(s["trades"]) == 1
    assert s["account"]["capital_used"] == 195_500.0 and s["account"]["capital_free"] == pytest.approx(2_500_000 - 195_500)

    def down(trades):
        raise live_pnl.LiveUnavailable("Kite is not connected today. Use Connect Kite.")

    monkeypatch.setattr(live_pnl, "fetch_quotes", down)
    position._margin_cache.clear()
    at.feed = Feed(error=FeedError("Kite is not connected today"))
    s = position.snapshot(at, NOW)
    assert s["quotes"]["ok"] is False and "not connected" in s["quotes"]["reason"]
    assert s["trades"][0]["pnl"] is None and s["trades"][0]["capital"]["source"] == "max_risk"


def test_no_open_trade_gives_an_empty_card(tmp_path):
    lg = Ledger(tmp_path / "e.db")
    at = SimpleNamespace(ledger=lg, feed=Feed(), _journal_exists=lambda: False)
    assert position.snapshot(at, NOW)["trades"] == []


def test_endpoint_needs_login(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from api import auth
    from api.app import create_app
    from tests.test_autotrader import make_settings
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    auth.reset_lockouts()
    with TestClient(create_app(make_settings(tmp_path), load_market=False)) as c:
        assert c.get("/api/auto/position").status_code == 401
        assert c.post("/api/auth/login", json={"password": "pw-123456"}).status_code == 200
        assert c.get("/api/auto/position").json()["trades"] == []
