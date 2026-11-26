"""Panel users (login, create, password change, roles), MT5 account switching and trade source labels."""
import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def app_env(monkeypatch, tmp_path):
    monkeypatch.setenv("COACH_DB_PATH", str(tmp_path / "coach.db"))
    monkeypatch.setenv("DASHBOARD_USER", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "admin-pass-1")
    monkeypatch.delenv("DASHBOARD_RESET_PASSWORD", raising=False)
    import app.main as main
    main = importlib.reload(main)
    monkeypatch.setattr(main.autopilot, "start", lambda: None)
    monkeypatch.setattr(main.autopilot, "stop", lambda: None)
    return main


def login(client, user, pw):
    return client.post("/login", data={"username": user, "password": pw}, follow_redirects=False)


def test_env_admin_is_bootstrapped_and_can_change_password(app_env):
    with TestClient(app_env.app) as c:
        assert login(c, "admin", "admin-pass-1").status_code == 303
        assert c.get("/api/me").json() == {"username": "admin", "role": "admin", "role_label": "Yönetici"}
        assert c.post("/api/me/password", json={"current_password": "wrong", "new_password": "newpass-123"}).status_code == 400
        assert c.post("/api/me/password", json={"current_password": "admin-pass-1", "new_password": "short"}).status_code == 400
        assert c.post("/api/me/password", json={"current_password": "admin-pass-1", "new_password": "newpass-123"}).status_code == 200
        assert c.get("/api/me").status_code == 200          # this browser keeps its (re-issued) session
    with TestClient(app_env.app) as c2:
        assert login(c2, "admin", "admin-pass-1").status_code == 401   # env password no longer works
        assert login(c2, "admin", "newpass-123").status_code == 303


def test_password_change_logs_out_other_sessions(app_env):
    with TestClient(app_env.app) as a, TestClient(app_env.app) as b:
        login(a, "admin", "admin-pass-1"); login(b, "admin", "admin-pass-1")
        assert b.get("/api/me").status_code == 200
        a.post("/api/me/password", json={"current_password": "admin-pass-1", "new_password": "newpass-123"})
        assert b.get("/api/me", follow_redirects=False).status_code == 401


def test_admin_creates_user_and_roles_are_enforced(app_env):
    with TestClient(app_env.app) as c:
        login(c, "admin", "admin-pass-1")
        assert c.post("/api/users", json={"username": "x", "password": "longenough", "role": "user"}).status_code == 400
        r = c.post("/api/users", json={"username": "ayse", "password": "ayse-pass-1", "role": "user"})
        assert r.status_code == 200 and [u["username"] for u in r.json()["users"]] == ["admin", "ayse"]
        assert c.post("/api/users", json={"username": "ayse", "password": "ayse-pass-1"}).status_code == 400
        assert c.delete("/api/users/admin").status_code == 400                    # not yourself
    with TestClient(app_env.app) as u:
        assert login(u, "ayse", "ayse-pass-1").status_code == 303
        assert u.get("/api/me").json()["role"] == "user"
        assert u.get("/api/users").status_code == 403
        assert u.post("/api/users", json={"username": "evil", "password": "evil-pass-1"}).status_code == 403
        assert u.get("/api/mt5/accounts").status_code == 403
        assert u.post("/api/mt5/accounts/switch", json={"login": 1, "server": "S", "password": "p"}).status_code == 403
    with TestClient(app_env.app) as c:
        login(c, "admin", "admin-pass-1")
        assert c.post("/api/users/ayse/password", json={"password": "reset-pass-1"}).status_code == 200
        assert c.delete("/api/users/ayse").status_code == 200
    with TestClient(app_env.app) as u:
        assert login(u, "ayse", "reset-pass-1").status_code == 401


def test_mt5_switch_saves_account_and_turns_autopilot_off(app_env, monkeypatch):
    calls = []

    def fake_switch(login, password, server):
        calls.append((login, password, server))
        if password != "good":
            return {"ok": False, "error": "MT5 girişi başarısız"}
        return {"ok": True, "account": {"login": login, "server": server, "name": "N", "currency": "USD",
                                        "trade_mode": 0, "balance": 1.0}}
    monkeypatch.setattr(app_env.connector, "switch_account", fake_switch)
    app_env.db.save_autopilot_settings({"enabled": True})
    with TestClient(app_env.app) as c:
        login(c, "admin", "admin-pass-1")
        assert c.post("/api/mt5/accounts/switch", json={"login": 555, "server": "Demo", "password": "bad"}).status_code == 400
        assert app_env.db.get_autopilot_settings()["enabled"] is True          # failure changes nothing
        r = c.post("/api/mt5/accounts/switch", json={"login": 555, "server": "Demo", "password": "good", "label": "Test"})
        body = r.json()
        assert r.status_code == 200 and body["autopilot_disabled"] is True
        assert app_env.db.get_autopilot_settings()["enabled"] is False
        assert body["accounts"] == [{"login": 555, "server": "Demo", "label": "Test"}]   # no password returned
        assert "good" not in r.text
        assert (app_env.connector.login_id, app_env.connector.server, app_env.connector.enforce_login) == (555, "Demo", True)
        # switching back to a saved account needs no password
        assert c.post("/api/mt5/accounts/switch", json={"login": 555, "server": "Demo"}).status_code == 200
        assert calls[-1] == (555, "good", "Demo")
        assert c.delete("/api/mt5/accounts/555", params={"server": "Demo"}).json()["accounts"] == []


def test_trade_source_labels():
    from app.analyzer import trade_source
    assert trade_source(202611, "MevO Auto") == "MevO"
    assert trade_source(202611, "MevO Firsat") == "Fırsat Manuel"
    assert trade_source(202611, "MevO Manuel") == "Panel Manuel"
    assert trade_source(202611, "MevO Panel") == "Panel Manuel"
    assert trade_source(0, "") == "Orijinal MT5"


def test_manual_scan_uses_the_chosen_timeframe(app_env, monkeypatch):
    seen = {}

    def fake_run_once(execute_trades=False, entry_tf=None, trend_tf=None):
        seen.update(execute=execute_trades, entry=entry_tf, trend=trend_tf)
        return {"ok": True, "opportunities": [], "entry_tf": entry_tf, "trend_tf": trend_tf}
    monkeypatch.setattr(app_env.autopilot, "run_once", fake_run_once)
    with TestClient(app_env.app) as c:
        login(c, "admin", "admin-pass-1")
        assert c.post("/api/opportunities/scan", params={"entry_tf": "H1", "trend_tf": "H4"}).status_code == 200
        assert seen == {"execute": False, "entry": "H1", "trend": "H4"}
        assert c.post("/api/opportunities/scan", params={"entry_tf": "X9"}).status_code == 400


def test_default_timeframe_is_h1():
    from app.coach_db import DEFAULT_AUTOPILOT
    assert (DEFAULT_AUTOPILOT["entry_tf"], DEFAULT_AUTOPILOT["trend_tf"]) == ("H1", "H4")


def test_stale_cached_page_is_told_to_reload(app_env):
    with TestClient(app_env.app) as c:
        login(c, "admin", "admin-pass-1")
        r = c.get("/api/dashboard")                       # old page: no version header
        assert r.status_code == 409 and "yenileyin" in r.json()["detail"]
        assert r.headers["clear-site-data"] == '"cache"'
        page = c.get("/")
        assert page.headers["cache-control"] == "no-cache" and 'const UI_VERSION = "4"' in page.text
        assert app_env.UI_VERSION == "4"


def _restart(monkeypatch, db_path, **env):
    import app.main as main
    for k in ("DASHBOARD_USER", "DASHBOARD_PASSWORD", "DASHBOARD_RESET_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("COACH_DB_PATH", str(db_path))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    main = importlib.reload(main)
    monkeypatch.setattr(main.autopilot, "start", lambda: None)
    monkeypatch.setattr(main.autopilot, "stop", lambda: None)
    return main


def test_changing_env_password_alone_keeps_db_password_but_reset_applies_it(monkeypatch, tmp_path):
    db = tmp_path / "coach.db"
    main = _restart(monkeypatch, db, DASHBOARD_USER="admin", DASHBOARD_PASSWORD="old-pass-123")
    with TestClient(main.app) as c:
        assert login(c, "admin", "old-pass-123").status_code == 303
    # .env changed to the new password without the reset flag: the stored password is unchanged
    main = _restart(monkeypatch, db, DASHBOARD_USER="admin", DASHBOARD_PASSWORD="11223344")
    with TestClient(main.app) as c:
        assert login(c, "admin", "11223344").status_code == 401
    # with DASHBOARD_RESET_PASSWORD=1 (and a stray trailing newline) the new password works
    main = _restart(monkeypatch, db, DASHBOARD_USER="admin", DASHBOARD_PASSWORD="11223344\n", DASHBOARD_RESET_PASSWORD="1")
    with TestClient(main.app) as c:
        assert login(c, "admin ", "11223344").status_code == 303     # trailing space in the user name is ignored
        assert c.get("/api/me").json()["role"] == "admin"


def test_reset_creates_the_env_admin_when_that_name_is_missing(monkeypatch, tmp_path):
    db = tmp_path / "coach.db"
    main = _restart(monkeypatch, db, DASHBOARD_USER="onur", DASHBOARD_PASSWORD="first-pass-1")
    with TestClient(main.app):
        assert main.db.count_users() == 1                          # "onur" is the only user
    main = _restart(monkeypatch, db, DASHBOARD_USER="admin", DASHBOARD_PASSWORD="11223344")
    with TestClient(main.app) as c:
        assert login(c, "admin", "11223344").status_code == 401   # without reset: not created
    main = _restart(monkeypatch, db, DASHBOARD_USER="admin", DASHBOARD_PASSWORD="11223344", DASHBOARD_RESET_PASSWORD="1")
    with TestClient(main.app) as c:
        assert login(c, "admin", "11223344").status_code == 303
        assert c.get("/api/me").json()["role"] == "admin"


def test_source_comes_from_the_opening_deal_not_from_a_mevo_close():
    from app.analyzer import analyze_snapshot
    base = {"order": 1, "volume": 0.1, "sl": 0.0, "tp": 0.0, "commission": 0.0, "swap": 0.0, "fee": 0.0, "symbol": "XAUUSD"}
    def snap(open_magic, open_comment):
        return {"broker_now_ts": 1_700_100_000, "open_positions": [], "orders": [], "deals": [
            dict(base, ticket=1, position_id=5, time=1_700_000_000, type=0, entry=0, price=100.0, profit=0.0,
                 magic=open_magic, comment=open_comment, reason=0),
            dict(base, ticket=2, position_id=5, time=1_700_003_600, type=1, entry=1, price=101.0, profit=10.0,
                 magic=202611, comment="MevO Close", reason=0)]}   # closed from the MevO panel
    phone = analyze_snapshot(snap(0, ""), window_days=90)["recent_trades"][0]
    assert phone["source"] == "Orijinal MT5"                        # opened in the MT5 phone app
    auto = analyze_snapshot(snap(202611, "MevO Auto"), window_days=90)["recent_trades"][0]
    assert auto["source"] == "MevO"
