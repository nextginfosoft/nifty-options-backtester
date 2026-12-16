"""Read-only viewer account: sees the Suggestions data, nothing else, and can change nothing."""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from api import auth
from api.app import create_app
from api.settings import load_settings
from tests.test_autotrader import FakeData, FakeFeed, H, make_settings

VIEWER_PW = "viewer-pass-123"


def _client(tmp_path, viewer=VIEWER_PW):
    auth.reset_lockouts()
    app = create_app(replace(make_settings(tmp_path), viewer_password=viewer), load_market=False)
    app.state.autotrader.feed, app.state.autotrader.data = FakeFeed(), FakeData()
    return app


def _login(app, password):
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"password": password})
    return c, r


@pytest.fixture()
def pair(tmp_path):
    app = _client(tmp_path)
    with TestClient(app) as admin:
        assert admin.post("/api/auth/login", json={"password": "pw-123456"}).json()["role"] == "admin"
        admin.post("/api/suggest/weekly/enable", json={"lots": 3}, headers=H)
        viewer, r = _login(app, VIEWER_PW)
        assert r.status_code == 200 and r.json()["role"] == "viewer"
        yield admin, viewer


def test_viewer_login_and_me(pair):
    admin, viewer = pair
    assert viewer.get("/api/auth/me").json() == {"authenticated": True, "role": "viewer"}
    assert admin.get("/api/auth/me").json() == {"authenticated": True, "role": "admin"}


def test_viewer_can_read_suggestions_but_not_account_figures(pair):
    admin, viewer = pair
    a = admin.get("/api/suggest/weekly").json()
    v = viewer.get("/api/suggest/weekly")
    assert v.status_code == 200
    assert a["journal"] is not None and v.json()["journal"] is None
    assert viewer.get("/api/suggest/intraday").status_code == 200
    assert viewer.get("/api/trades/live?journal_id=SUGW").status_code == 200


def test_viewer_cannot_change_anything(pair):
    _, viewer = pair
    for path, body in (("/api/suggest/weekly/enable", {}), ("/api/suggest/weekly/disable", None),
                       ("/api/suggest/weekly/approve", {"suggestion_id": 1}), ("/api/suggest/weekly/reject", {"suggestion_id": 1}),
                       ("/api/auto/enable", {}), ("/api/journals", {})):
        r = viewer.post(path, json=body, headers=H)
        assert r.status_code == 403, path


def test_viewer_can_read_the_four_screens(pair):
    _, viewer = pair
    for path in ("/api/status", "/api/status?journal_id=AUTO", "/api/signal", "/api/monitor?journal_id=AUTO", "/api/journals",
                 "/api/trades?journal_id=AUTO&status=all", "/api/trades/live?journal_id=AUTO", "/api/trades/live",
                 "/api/auto/status", "/api/auto/events?limit=6", "/api/auto/alerts", "/api/auto/backup", "/api/auto/position",
                 "/api/auto/position/history?trade_id=x", "/api/broker/status", "/api/broker/live"):
        assert viewer.get(path).status_code not in (401, 403), path


def test_viewer_cannot_read_other_data(pair):
    _, viewer = pair
    for path in ("/api/suggest/weekly/preview", "/api/suggest/weekly/exit-preview", "/api/suggest/weekly/events",
                 "/api/auto/preview", "/api/auto/exit-preview", "/api/auto/digest", "/api/auto/evidence",
                 "/api/broker/credentials", "/api/broker/kite/login-url", "/api/export/trades.csv?journal_id=AUTO",
                 "/api/journals/AUTO/daily-log"):
        assert viewer.get(path).status_code == 403, path
    # still public
    assert viewer.get("/api/health").status_code == 200


def test_viewer_cannot_write_on_the_new_screens(pair):
    _, viewer = pair
    for method, path in (("post", "/api/trades"), ("post", "/api/trades/T1/close?journal_id=AUTO"), ("delete", "/api/trades/T1?journal_id=AUTO"),
                         ("post", "/api/market/refresh"), ("put", "/api/auto/alerts"), ("post", "/api/auto/backup/run"),
                         ("post", "/api/auto/disable")):
        r = getattr(viewer, method)(path, headers=H, **({} if method == "delete" else {"json": {}}))
        assert r.status_code == 403, (method, path)


def test_wrong_password_and_disabled_viewer(tmp_path):
    app = _client(tmp_path)
    with TestClient(app) as c:
        assert c.post("/api/auth/login", json={"password": "nope"}).status_code == 401
    app = _client(tmp_path, viewer=None)
    with TestClient(app) as c:
        assert c.post("/api/auth/login", json={"password": VIEWER_PW}).status_code == 401


def test_old_tokens_without_a_role_are_admin():
    secret = "s" * 40
    legacy = auth.make_token(secret, 1)             # no role field in the payload
    assert auth.token_role(secret, legacy) == "admin"
    assert auth.token_role(secret, auth.make_token(secret, 1, role="viewer")) == "viewer"
    assert auth.token_role(secret, legacy + "x") is None
    assert auth.token_role(secret, auth.make_token(secret, 1, now=0)) is None   # expired
    assert auth.verify_token(secret, legacy) is True


def test_viewer_password_rules(monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "same-password")
    monkeypatch.setenv("VIEWER_PASSWORD", "same-password")
    with pytest.raises(RuntimeError, match="differ"):
        load_settings()
    monkeypatch.setenv("VIEWER_PASSWORD", "  ")
    assert load_settings().viewer_password is None
    monkeypatch.setenv("VIEWER_PASSWORD", "another-password")
    assert load_settings().viewer_password == "another-password"
    monkeypatch.setenv("VIEWER_PASSWORD", "user@2026")   # 9 characters is fine
    assert load_settings().viewer_password == "user@2026"
