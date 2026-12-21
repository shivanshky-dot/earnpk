import importlib
import os
import sys
import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test_earnpk.db"
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("SQLITE_DB_PATH", str(db_file))
    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-0123456789")
    monkeypatch.setenv("ADMIN_PASSWORD", "testadmin123")
    monkeypatch.setenv("FORCE_HTTPS", "false")

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    if "database" in sys.modules:
        importlib.reload(sys.modules["database"])
    else:
        importlib.import_module("database")

    if "app" in sys.modules:
        app_mod = importlib.reload(sys.modules["app"])
    else:
        app_mod = importlib.import_module("app")

    app_mod.app.config["TESTING"] = True
    with app_mod.app.test_client() as test_client:
        yield test_client, app_mod


def test_health_and_auth_guards(client):
    c, _ = client
    res = c.get("/health")
    assert res.status_code == 200
    assert res.get_json() == {"status": "ok", "db": "sqlite"}

    # /whichdb must require admin authentication
    res = c.get("/whichdb")
    assert res.status_code == 302
    assert "/admin/login" in res.headers["Location"]

    # / must redirect unauthenticated users to /login
    res = c.get("/")
    assert res.status_code == 302
    assert "/login" in res.headers["Location"]

    # 405 must not be masked as 500
    res = c.get("/api/color/bet")
    assert res.status_code == 405


def test_full_user_admin_game_and_wallet_flow(client, monkeypatch):
    c, app_mod = client

    # Register user 1
    res = c.post("/register_user", json={
        "username": "alice_epk",
        "email": "alice@example.com",
        "password": "password123",
    })
    assert res.status_code == 200
    assert res.get_json()["success"] is True

    # Dashboard loads
    res = c.get("/")
    assert res.status_code == 200
    assert b"alice_epk" in res.data

    res = c.get("/dashboard_data")
    assert res.status_code == 200
    assert res.get_json()["success"] is True

    # Admin login with configured ADMIN_PASSWORD
    res = c.post("/admin/login", json={"password": "wrong"})
    assert res.get_json()["success"] is False
    res = c.post("/admin/login", json={"password": "testadmin123"})
    assert res.get_json()["success"] is True

    # Admin dashboard & /whichdb work when authenticated
    assert c.get("/admin").status_code == 200
    assert c.get("/whichdb").status_code == 200

    # Enable features via admin settings
    res = c.post("/admin/api/settings/update", json={
        "color_game_enabled": "true",
        "cricket_enabled": "true",
        "deposit_enabled": "true",
        "withdrawal_referral_required": "false",
    })
    assert res.get_json()["success"] is True

    # Add balance & test deposit approval
    res = c.post("/admin/api/add_balance", json={"user_id": 1, "amount": 500})
    assert res.get_json()["success"] is True

    res = c.post("/deposit/create", json={
        "amount": 250,
        "utr": "UTR987654321",
        "name": "Alice",
        "mobile": "9876543210",
    })
    assert res.get_json()["success"] is True
    res = c.post("/admin/api/deposit/1/approve")
    assert res.get_json()["success"] is True

    # Free prediction status & claim
    res = c.get("/api/color/free_status")
    assert res.get_json() == {"success": True, "claimed": False, "color": None}
    res = c.post("/api/color/free_prediction")
    assert res.get_json()["success"] is True
    res = c.get("/api/color/free_status")
    assert res.get_json()["claimed"] is True

    # Color game page, round, and bet (avoid round-closing <5s boundary flakiness)
    assert c.get("/color-game").status_code == 200
    monkeypatch.setattr(app_mod, "get_or_create_round", lambda mode="fast": (
        {"id": 1, "round_number": 999999, "mode": mode}, 30
    ))
    conn = app_mod.get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO color_rounds (id, round_number, mode, status) VALUES (1, 999999, 'fast', 'open') ON CONFLICT DO NOTHING"
    )
    conn.commit()
    cur.close()
    conn.close()

    res = c.post("/api/color/bet", json={"color": "red", "amount": 50, "mode": "fast"})
    data = res.get_json()
    assert data["success"] is True
    assert data["new_balance"] == pytest.approx(700.0)

    # Atomic balance guard blocks over-spending
    res = c.post("/api/color/bet", json={"color": "red", "amount": 5000, "mode": "fast"})
    assert res.get_json()["success"] is False

    # Cricket pages, match insertion, bet placement, and manual settlement
    assert c.get("/cricket").status_code == 200
    assert c.get("/api/cricket/matches").get_json()["success"] is True

    conn = app_mod.get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO cricket_matches
        (match_id, series_name, match_desc, match_format, team1_name, team1_short, team2_name, team2_short, status, is_bettable)
        VALUES ('m101', 'Test Cup', 'IND vs AUS', 'T20', 'India', 'IND', 'Australia', 'AUS', 'live', TRUE)
    """)
    conn.commit()
    cur.close()
    conn.close()

    res = c.get("/api/cricket/match/m101")
    match_data = res.get_json()
    assert match_data["success"] is True
    odds = match_data["markets"]["match_winner"]["selections"][0]["odds"]

    res = c.post("/api/cricket/place_bet", json={
        "match_id": "m101",
        "market_type": "match_winner",
        "selection": "IND",
        "amount": 100,
        "odds": odds,
    })
    assert res.get_json()["success"] is True

    res = c.post("/admin/api/cricket/manual_settle/m101", json={"winner": "IND", "market_type": "match_winner"})
    assert res.get_json()["success"] is True

    # Verify remaining user & admin pages/APIs render and execute without 500 errors
    for route in [
        "/deposit",
        "/api/referral_data",
        "/api/daily_claim_info",
        "/api/color/current_round",
        "/api/color/ticker",
        "/api/color/my_bets",
        "/cricket/my-bets",
        "/cricket/history",
        "/api/cricket/my_bets",
        "/api/cricket/my_history",
        "/admin/bets",
        "/admin/api/bets/live",
        "/admin/api/stats",
        "/admin/api/users_list",
        "/admin/cricket",
        "/admin/cricket/bets",
        "/admin/cricket/matches",
        "/admin/cricket/user/1",
    ]:
        resp = c.get(route)
        assert resp.status_code == 200, f"Route {route} returned {resp.status_code}"

    # Verify live color round endpoint works with real DB round creation
    assert c.get("/api/color/round?mode=fast").get_json()["success"] is True

    # Verify /api/cron/cricket auth and /admin/api/users_list search
    assert c.get("/api/cron/cricket").status_code == 200  # admin session is logged in
    assert c.get("/admin/api/users_list?q=alice").get_json()["users"][0]["username"] == "alice_epk"
    monkeypatch.setenv("CRON_SECRET", "my-cron-secret")
    c.get("/admin/logout")
    assert c.get("/api/cron/cricket").status_code == 403
    assert c.get("/api/cron/cricket", headers={"Authorization": "Bearer my-cron-secret"}).status_code == 200

    # Withdrawal flow & insufficient balance check
    res = c.post("/withdrawal/request", json={
        "amount": 200,
        "bank_name": "SBI",
        "bank_acc": "1234567890",
        "ifsc": "SBIN0001234",
        "holder_name": "Alice",
        "mobile": "9876543210",
    })
    assert res.get_json()["success"] is True

    # Verify bank account was atomically locked inside the withdrawal transaction
    conn = app_mod.get_db()
    cur = conn.cursor()
    cur.execute("SELECT user_id FROM bank_accounts_locked WHERE bank_acc=%s", ("1234567890",))
    assert cur.fetchone()["user_id"] == 1
    cur.close()
    conn.close()

    res = c.post("/withdrawal/request", json={
        "amount": 999999,
        "bank_name": "SBI",
        "bank_acc": "1234567890",
        "ifsc": "SBIN0001234",
        "holder_name": "Alice",
        "mobile": "9876543210",
    })
    assert res.get_json()["success"] is False
