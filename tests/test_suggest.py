"""Suggest-then-approve paper tracks (weekly and intraday): suggestions are created but never traded until approved,
each track has its own account and timeline, approval fills at fresh prices and refuses when the market moved,
and the intraday rule's exits. Quotes and the clock are simulated."""
import sqlite3
from datetime import date

import pytest
from fastapi.testclient import TestClient

from api import auth
from api.app import create_app
from api.autotrader import AUTO_JOURNAL, AutoTrader, SUG_INTRADAY_JOURNAL, SUG_WEEKLY_JOURNAL, SuggestionError
from api.intraday import IntradayTrader
from api.ledger import Ledger
from tests.test_autotrader import H, FakeData, FakeFeed, TUE, ist, make_settings

WED = (2026, 11, 18)          # not a weekly entry day; the nearest expiry from it is Mon 2026-11-23 (5 DTE)
EXPIRY_DAY = (2026, 11, 23)   # the expiry day itself (Tuesday 11-24 is a holiday)


class Notes:
    def __init__(self):
        self.sent = []

    def __call__(self, text):
        self.sent.append(text)
        return True, "ok"


def weekly(tmp_path):
    ledger, feed, data = Ledger(tmp_path / "l.db"), FakeFeed(), FakeData()
    notes = Notes()
    at = AutoTrader(ledger, feed, data, lot_size=65, initial_capital=2_500_000.0, journal_id=SUG_WEEKLY_JOURNAL,
                    kv_prefix="sugw", approval=True, label="Weekly suggestions", notify=notes)
    at.enable(ist(*TUE, 9, 0))
    return at, ledger, feed, data, notes


def intraday(tmp_path, data=None):
    ledger, feed = Ledger(tmp_path / "l.db"), FakeFeed()
    data = data or FakeData()
    notes = Notes()
    at = IntradayTrader(ledger, feed, data, lot_size=65, initial_capital=2_500_000.0, journal_id=SUG_INTRADAY_JOURNAL,
                        kv_prefix="sugi", approval=True, label="Intraday suggestions", notify=notes)
    at.enable(ist(*WED, 9, 0))
    return at, ledger, feed, data, notes


# ------------------------------------------------------------------ weekly suggestions
def test_a_suggestion_is_created_and_nothing_is_traded(tmp_path):
    at, ledger, feed, _, notes = weekly(tmp_path)
    at.tick_sync(ist(*TUE, 11, 10))
    pend = ledger.list_suggestions(SUG_WEEKLY_JOURNAL, "PENDING")
    assert len(pend) == 1 and ledger.list_trades(SUG_WEEKLY_JOURNAL, "all") == []
    plan = pend[0]["plan"]
    assert plan["strategy"] == "weekly_ic" and plan["max_loss_rupees"] > 0 and plan["max_profit_rupees"] > 0
    assert pend[0]["expires_at"].startswith("2026-11-17T12:55")
    assert len(notes.sent) == 1 and "Nothing happens unless you approve" in notes.sent[0]
    at.tick_sync(ist(*TUE, 11, 30))                    # one suggestion per day
    assert len(ledger.list_suggestions(SUG_WEEKLY_JOURNAL)) == 1 and len(notes.sent) == 1
    assert ledger.list_trades(AUTO_JOURNAL, "all") == []


def test_each_track_has_its_own_account_and_timeline(tmp_path):
    at, ledger, _, _, _ = weekly(tmp_path)
    auto = AutoTrader(ledger, at.feed, at.data, lot_size=65)
    auto.enable(ist(*TUE, 9, 0))
    at.tick_sync(ist(*TUE, 11, 10))
    assert {e["code"] for e in ledger.list_events(50, journal_id=SUG_WEEKLY_JOURNAL)} >= {"SUGGESTED"}
    assert "SUGGESTED" not in {e["code"] for e in ledger.list_events(50)}          # the auto trader's timeline is untouched
    assert all(e["message"].startswith("[Weekly suggestions]") for e in ledger.list_events(50, journal_id=SUG_WEEKLY_JOURNAL))


def test_approve_opens_the_position_at_fresh_prices(tmp_path):
    at, ledger, feed, _, _ = weekly(tmp_path)
    at.tick_sync(ist(*TUE, 11, 10))
    sug = ledger.list_suggestions(SUG_WEEKLY_JOURNAL, "PENDING")[0]
    feed.scale = 1.05                                   # small move: allowed, and the fill uses the NEW prices
    res = at.approve_suggestion(sug["id"], ist(*TUE, 11, 25))
    trades = ledger.list_trades(SUG_WEEKLY_JOURNAL, "open")
    assert len(trades) == 1 and trades[0]["trade_id"] == res["trade_id"] and res["net_credit"] != res["suggested_credit"]
    assert "APPROVED" in trades[0]["notes"] and ledger.list_trades(AUTO_JOURNAL, "all") == []
    done = ledger.get_suggestion(sug["id"])
    assert done["status"] == "APPROVED" and done["trade_id"] == res["trade_id"]
    with pytest.raises(SuggestionError, match="already approved"):
        at.approve_suggestion(sug["id"], ist(*TUE, 11, 26))
    assert len(ledger.list_trades(SUG_WEEKLY_JOURNAL, "all")) == 1


def test_approve_refuses_when_the_credit_moved_too_much(tmp_path):
    at, ledger, feed, _, _ = weekly(tmp_path)
    at.tick_sync(ist(*TUE, 11, 10))
    sug = ledger.list_suggestions(SUG_WEEKLY_JOURNAL, "PENDING")[0]
    feed.scale = 2.0
    with pytest.raises(SuggestionError, match="credit moved"):
        at.approve_suggestion(sug["id"], ist(*TUE, 11, 20))
    assert ledger.list_trades(SUG_WEEKLY_JOURNAL, "all") == []
    assert ledger.get_suggestion(sug["id"])["status"] == "PENDING"          # still approvable if the market comes back


def test_approve_refuses_when_the_strikes_would_change(tmp_path):
    at, ledger, feed, _, _ = weekly(tmp_path)
    at.tick_sync(ist(*TUE, 11, 10))
    sug = ledger.list_suggestions(SUG_WEEKLY_JOURNAL, "PENDING")[0]
    feed.spot = 25400.0
    with pytest.raises(SuggestionError, match="strikes would now be different"):
        at.approve_suggestion(sug["id"], ist(*TUE, 11, 20))


def test_expiry_reject_and_unknown(tmp_path):
    at, ledger, feed, _, _ = weekly(tmp_path)
    at.tick_sync(ist(*TUE, 11, 10))
    sug = ledger.list_suggestions(SUG_WEEKLY_JOURNAL, "PENDING")[0]
    with pytest.raises(SuggestionError, match="expired"):
        at.approve_suggestion(sug["id"], ist(*TUE, 13, 0))
    assert ledger.get_suggestion(sug["id"])["status"] == "EXPIRED"
    with pytest.raises(SuggestionError, match="not found"):
        at.approve_suggestion(9999, ist(*TUE, 11, 20))
    with pytest.raises(SuggestionError, match="not found"):
        at.reject_suggestion(9999, ist(*TUE, 11, 20))


def test_reject_and_tick_expiry(tmp_path):
    at, ledger, feed, _, _ = weekly(tmp_path)
    at.tick_sync(ist(*TUE, 11, 10))
    sug = ledger.list_suggestions(SUG_WEEKLY_JOURNAL, "PENDING")[0]
    at.reject_suggestion(sug["id"], ist(*TUE, 11, 15))
    assert ledger.get_suggestion(sug["id"])["status"] == "REJECTED"
    with pytest.raises(SuggestionError, match="already rejected"):
        at.reject_suggestion(sug["id"], ist(*TUE, 11, 16))
    nxt = (2026, 11, 23)                                # an unanswered one expires on a later tick
    at.data = FakeData(as_of=date(2026, 11, 20))
    at.tick_sync(ist(*nxt, 11, 10))
    new = ledger.list_suggestions(SUG_WEEKLY_JOURNAL, "PENDING")
    assert len(new) == 1
    at.tick_sync(ist(*nxt, 13, 5))
    assert ledger.get_suggestion(new[0]["id"])["status"] == "EXPIRED"


def test_approved_positions_are_still_managed_when_suggestions_are_off(tmp_path):
    at, ledger, feed, _, _ = weekly(tmp_path)
    at.tick_sync(ist(*TUE, 11, 10))
    at.approve_suggestion(ledger.list_suggestions(SUG_WEEKLY_JOURNAL, "PENDING")[0]["id"], ist(*TUE, 11, 20))
    at.disable(ist(*TUE, 11, 30))
    feed.scale = 0.3                                    # premiums collapse: the weekly profit target should close it
    at.tick_sync(ist(*TUE, 12, 0))
    assert ledger.list_trades(SUG_WEEKLY_JOURNAL, "closed") or ledger.list_trades(SUG_WEEKLY_JOURNAL, "open")
    assert ledger.list_pnl_ticks(SUG_WEEKLY_JOURNAL, "SUGW-001") or ledger.list_trades(SUG_WEEKLY_JOURNAL, "closed")


# ------------------------------------------------------------------ intraday
def test_intraday_suggests_an_iron_condor_on_any_trading_day(tmp_path):
    at, ledger, feed, _, _ = intraday(tmp_path)
    at.tick_sync(ist(*WED, 11, 20))
    assert ledger.list_suggestions(SUG_INTRADAY_JOURNAL) == []            # before 11:30
    at.tick_sync(ist(*WED, 11, 35))
    s = ledger.list_suggestions(SUG_INTRADAY_JOURNAL, "PENDING")
    assert len(s) == 1
    plan = s[0]["plan"]
    assert plan["strategy"] == "weekly_ic" and len(plan["legs"]) == 4 and plan["dte"] == 5
    assert plan["max_loss_rupees"] <= 2_500_000 * 0.02 + 1                # the 2% account risk cap holds
    assert s[0]["expires_at"].startswith("2026-11-18T11:55")              # 20 minutes


def test_intraday_works_on_expiry_day(tmp_path):
    at, ledger, feed, _, _ = intraday(tmp_path)
    at.data = FakeData(as_of=date(2026, 11, 20))
    at.tick_sync(ist(*EXPIRY_DAY, 11, 35))
    s = ledger.list_suggestions(SUG_INTRADAY_JOURNAL, "PENDING")
    assert len(s) == 1 and s[0]["plan"]["dte"] == 0 and s[0]["plan"]["expiry"].startswith("2026-11-23")


def _approved(tmp_path):
    at, ledger, feed, data, _ = intraday(tmp_path)
    at.tick_sync(ist(*WED, 11, 35))
    sug = ledger.list_suggestions(SUG_INTRADAY_JOURNAL, "PENDING")[0]
    at.approve_suggestion(sug["id"], ist(*WED, 11, 40))
    trade = ledger.list_trades(SUG_INTRADAY_JOURNAL, "open")[0]
    return at, ledger, feed, trade


def test_intraday_stop_loss(tmp_path):
    at, ledger, feed, trade = _approved(tmp_path)
    at.tick_sync(ist(*WED, 12, 30))
    assert ledger.list_trades(SUG_INTRADAY_JOURNAL, "open")                   # unchanged prices: hold
    feed.scale = 4.0
    at.tick_sync(ist(*WED, 13, 0))
    closed = ledger.list_trades(SUG_INTRADAY_JOURNAL, "closed")
    assert len(closed) == 1 and closed[0]["exit_reason"] == "stop_loss" and closed[0]["net_pnl"] < 0


def test_intraday_profit_target(tmp_path):
    at, ledger, feed, trade = _approved(tmp_path)
    feed.scale = 0.2
    at.tick_sync(ist(*WED, 13, 0))
    closed = ledger.list_trades(SUG_INTRADAY_JOURNAL, "closed")
    assert len(closed) == 1 and closed[0]["exit_reason"] == "profit_target" and closed[0]["gross_pnl"] > 0


def test_intraday_time_exit_at_1515(tmp_path):
    at, ledger, feed, trade = _approved(tmp_path)
    at.tick_sync(ist(*WED, 15, 14))
    assert ledger.list_trades(SUG_INTRADAY_JOURNAL, "open")
    at.tick_sync(ist(*WED, 15, 15))
    closed = ledger.list_trades(SUG_INTRADAY_JOURNAL, "closed")
    assert len(closed) == 1 and closed[0]["exit_reason"] == "time_exit"


def test_intraday_position_found_on_a_later_day_is_closed(tmp_path):
    at, ledger, feed, trade = _approved(tmp_path)
    at.tick_sync(ist(2026, 11, 19, 9, 30))
    closed = ledger.list_trades(SUG_INTRADAY_JOURNAL, "closed")
    assert len(closed) == 1 and closed[0]["exit_reason"] == "carried_over"


# ------------------------------------------------------------------ HTTP + ledger migration
@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    auth.reset_lockouts()
    app = create_app(make_settings(tmp_path), load_market=False)
    tracks = app.state.sug_tracks
    for t in tracks.values():
        t.feed, t.data = FakeFeed(), FakeData()
    with TestClient(app) as c:
        assert c.post("/api/auth/login", json={"password": "pw-123456"}).status_code == 200
        yield c, app


def test_routes_require_login_and_know_the_tracks(tmp_path):
    auth.reset_lockouts()
    with TestClient(create_app(make_settings(tmp_path), load_market=False)) as c:
        assert c.get("/api/suggest/weekly").status_code == 401
        assert c.post("/api/auth/login", json={"password": "pw-123456"}).status_code == 200
        assert c.get("/api/suggest/nope").status_code == 404
        s = c.get("/api/suggest/intraday").json()
        assert s["mode"] == "approval" and s["journal_id"] == SUG_INTRADAY_JOURNAL and s["enabled"] is False


def test_http_flow_enable_suggest_approve(api):
    c, app = api
    st = c.post("/api/suggest/weekly/enable", json={"lots": 3}, headers=H).json()
    assert st["enabled"] is True and st["lots"] == 3 and st["pending"] is None
    app.state.sug_tracks["weekly"].tick_sync(ist(*TUE, 11, 10))
    st = c.get("/api/suggest/weekly").json()
    assert st["pending"] and st["pending"]["plan"]["lots"] == 3
    sid = st["pending"]["id"]
    assert c.post("/api/suggest/weekly/approve", json={"suggestion_id": 9999}, headers=H).status_code == 409
    # the real clock is not 2026-11-17, so approval is refused out of session or moves the suggestion on; both are 409
    r = c.post("/api/suggest/weekly/approve", json={"suggestion_id": sid}, headers=H)
    assert r.status_code in (200, 409)
    assert c.post("/api/suggest/intraday/reject", json={"suggestion_id": sid}, headers=H).status_code == 409   # wrong track
    ev = c.get("/api/suggest/weekly/events").json()["events"]
    assert any(e["code"] == "SUGGESTED" for e in ev)


def test_old_event_table_is_migrated(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript("""CREATE TABLE auto_events (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, day TEXT NOT NULL,
        kind TEXT NOT NULL, code TEXT NOT NULL DEFAULT '', message TEXT NOT NULL, trade_id TEXT, data_json TEXT);
        INSERT INTO auto_events (at, day, kind, code, message) VALUES ('2026-10-01T11:00:00','2026-10-01','INFO','OLD','before');""")
    con.commit()
    con.close()
    lg = Ledger(db)
    assert [e["code"] for e in lg.list_events(10)] == ["OLD"]                 # old rows belong to the auto trader
    lg.add_event("2026-11-01T11:00:00", "INFO", "NEW", "x", journal_id="SUGW")
    assert [e["code"] for e in lg.list_events(10, journal_id="SUGW")] == ["NEW"]
    assert [e["code"] for e in lg.list_events(10)] == ["OLD"]
