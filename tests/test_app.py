import importlib
import os
import sys
import mongomock
import pytest


@pytest.fixture(params=["sqlite", "mongodb"])
def client(request, tmp_path, monkeypatch):
    backend = request.param
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

    monkeypatch.setenv("DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-0123456789")
    monkeypatch.setenv("ADMIN_PASSWORD", "testadmin123")
    monkeypatch.setenv("FORCE_HTTPS", "false")

    if backend == "mongodb":
        mock_client = mongomock.MongoClient()
        import mongo_adapter
        monkeypatch.setattr(mongo_adapter, "create_mongo_client", lambda uri, is_serverless=False: mock_client)
        monkeypatch.setenv("MONGODB_URI", "mongodb://localhost:27017/earnpk_test")
        monkeypatch.setenv("MONGODB_DB_NAME", "earnpk_test")
        monkeypatch.setenv("DATABASE_URL", "")
    else:
        db_file = tmp_path / "test_earnpk.db"
        monkeypatch.setenv("MONGODB_URI", "")
        monkeypatch.setenv("DATABASE_URL", "")
        monkeypatch.setenv("SQLITE_DB_PATH", str(db_file))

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
        yield test_client, app_mod, backend


def test_health_and_auth_guards(client):
    c, _, backend = client
    res = c.get("/health")
    assert res.status_code == 200
    assert res.get_json() == {"status": "ok", "db": backend}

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
    c, app_mod, _ = client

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
    dash = res.get_json()
    assert dash["success"] is True
    ref_code = dash["referral_code"]
    assert ref_code.startswith("EPK-")

    # Duplicate email/username rejected cleanly while logged out
    c.get("/logout")
    dup = c.post("/register_user", json={
        "username": "alice_epk",
        "email": "alice2@example.com",
        "password": "password123",
    })
    assert dup.get_json()["success"] is False

    # Register referred user 2, then log back in as user 1
    res = c.post("/register_user", json={
        "username": "bob_epk",
        "email": "bob@example.com",
        "password": "password123",
        "referral_code": ref_code,
    })
    assert res.get_json()["success"] is True
    assert res.get_json()["referral_bonus"] is True
    c.get("/logout")

    res = c.post("/login", json={"email": "alice@example.com", "password": "password123"})
    assert res.get_json()["success"] is True

    # Admin login with configured ADMIN_PASSWORD
    res = c.post("/admin/login", json={"password": "wrong"})
    assert res.get_json()["success"] is False
    res = c.post("/admin/login", json={"password": "testadmin123"})
    assert res.get_json()["success"] is True

    # Admin dashboard & /whichdb work when authenticated
    assert c.get("/admin").status_code == 200
    assert c.get("/whichdb").status_code == 200
    assert c.get("/admin/api/user/1").get_json()["success"] is True

    # Admin task add / bulk add / delete & user update
    res = c.post("/admin/api/task/add", json={
        "mobile": "9876543210",
        "user_id": 1,
        "earned": 20,
        "give_reward": True,
    })
    assert res.get_json()["success"] is True

    res = c.post("/admin/api/task/bulk_add", json={
        "mobiles": "9876543211\n9876543212",
        "user_id": 1,
        "earned": 20,
        "give_reward": True,
    })
    assert res.get_json()["added"] == 2

    res = c.post("/admin/api/task/1/delete", json={"deduct": True})
    assert res.get_json()["success"] is True

    res = c.post("/admin/api/user/1/update", json={
        "mobile": "9876543211",
        "bank_name": "SBI",
        "notes": "verified",
    })
    assert res.get_json()["success"] is True

    # Daily claim works after tasks completed
    res = c.post("/api/claim_daily")
    assert res.get_json()["success"] is True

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

    # Color game page, round, and bet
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

    bal_before = c.get("/dashboard_data").get_json()["balance"]
    res = c.post("/api/color/bet", json={"color": "red", "amount": 50, "mode": "fast"})
    data = res.get_json()
    assert data["success"] is True
    assert data["new_balance"] == pytest.approx(bal_before - 50.0)

    # Settle color round
    assert app_mod.settle_round(1) in ("red", "green", "violet")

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

    # Verify all remaining GET pages/APIs render & query cleanly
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
        "/admin/bets?status=won&color=red&mode=fast&user=alice",
        "/admin/api/bets/live",
        "/admin/api/stats",
        "/admin/api/users_list",
        "/admin/api/users_list?q=alice",
        "/admin/cricket",
        "/admin/cricket/bets",
        "/admin/cricket/bets?status=won&user=alice",
        "/admin/cricket/matches",
        "/admin/cricket/user/1",
    ]:
        resp = c.get(route)
        assert resp.status_code == 200, f"Route {route} returned {resp.status_code}"

    # Verify live color round endpoint works with real DB round creation
    assert c.get("/api/color/round?mode=fast").get_json()["success"] is True

    # Verify /api/cron/cricket auth
    assert c.get("/api/cron/cricket").status_code == 200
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

    # Re-login as admin and test bank block/unblock + user deletion
    assert c.post("/admin/login", json={"password": "testadmin123"}).get_json()["success"] is True
    assert c.post("/admin/api/bank/block", json={"user_id": 1, "reason_category": "Fraud"}).get_json()["success"] is True
    assert c.post("/admin/api/bank/unblock", json={"user_id": 1}).get_json()["success"] is True
    assert c.post("/admin/api/user/2/delete").get_json()["success"] is True

    # Verify separated admin settings hub & section pages
    for sroute in [
        "/admin/settings",
        "/admin/settings/general",
        "/admin/settings/tasks",
        "/admin/settings/payments",
        "/admin/settings/wingo",
        "/admin/settings/cricket",
    ]:
        sr = c.get(sroute)
        assert sr.status_code == 200, f"Settings route {sroute} returned {sr.status_code}"

    # Verify split payout: NEW number vs FORGOT/EXISTING number
    assert c.post("/admin/api/settings/update", json={
        "task_reward": "25",
        "task_reward_forgot": "8",
    }).get_json()["success"] is True

    # Auth guard check on settings page
    c.get("/admin/logout")
    assert c.get("/admin/settings/tasks").status_code == 302

    # Mock MantriPK upstream calls so both flows are tested end-to-end
    monkeypatch.setattr(app_mod, "api_call_with_retry", lambda *a, **kw: {"res": 1, "resMsg": "OK"})
    monkeypatch.setattr(app_mod, "api_call_authenticated", lambda *a, **kw: {"res": 1, "resMsg": "OK"})

    # 1. NEW ID flow -> expects ₹25
    bal0 = c.get("/dashboard_data").get_json()["balance"]
    assert c.post("/api/sendOTP", json={"mobile": "9111111111"}).get_json()["res"] == 1
    assert c.post("/api/register", json={"mobile": "9111111111", "code": "1234"}).get_json()["res"] == 1
    assert c.post("/api/addBankCard", json={"mobileNumber": "9111111111", "code": "1234"}).get_json()["res"] == 1
    assert c.post("/api/changeWithdrawPsw", json={"mobile": "9111111111", "code": "1234"}).get_json()["res"] == 1
    r_new = c.post("/task/complete", json={"mobile": "9111111111"}).get_json()
    assert r_new["success"] is True
    assert r_new["flow_type"] == "new"
    assert r_new["earned"] == pytest.approx(25.0)
    assert c.get("/dashboard_data").get_json()["balance"] == pytest.approx(bal0 + 25.0)

    # 2. FORGOT / EXISTING ID flow -> expects ₹8
    bal1 = c.get("/dashboard_data").get_json()["balance"]
    assert c.post("/api/sendOTP", json={"mobile": "9222222222"}).get_json()["res"] == 1
    assert c.post("/api/resetPassword", json={"mobile": "9222222222", "code": "1234"}).get_json()["res"] == 1
    assert c.post("/api/addBankCard", json={"mobileNumber": "9222222222", "code": "1234"}).get_json()["res"] == 1
    assert c.post("/api/changeWithdrawPsw", json={"mobile": "9222222222", "code": "1234"}).get_json()["res"] == 1
    r_forgot = c.post("/task/complete", json={"mobile": "9222222222"}).get_json()
    assert r_forgot["success"] is True
    assert r_forgot["flow_type"] == "forgot"
    assert r_forgot["earned"] == pytest.approx(8.0)
    assert c.get("/dashboard_data").get_json()["balance"] == pytest.approx(bal1 + 8.0)

    # Verify dashboard dynamically fetches normal & special rewards and hides forgot/reset wording
    dash_html = c.get("/").data.decode("utf-8")
    assert "Win up to" in dash_html
    assert "Normal Number: <strong>₹8</strong>" in dash_html
    assert "Special Number: <strong>₹25</strong>" in dash_html
    assert "Forgot / Existing ID" not in dash_html
    # Verify Step 4 does not make a redundant client /api/login call with stale password
    assert "fetch('/api/login'" not in dash_html
    assert "earnStepper" in dash_html

    # Verify task_config exposes both reward rates
    cfg = c.get("/api/get_task_config").get_json()
    assert cfg["task_reward"] == "25"
    assert cfg["task_reward_forgot"] == "8"

    # Verify blocked/already-used numbers cannot trigger OTP, register, OR forget password
    assert c.post("/api/check_mobile", json={"mobile": "9111111111"}).get_json()["exists"] is True
    assert c.post("/api/sendOTP", json={"mobile": "9111111111"}).get_json()["res"] == 0
    assert c.post("/api/register", json={"mobile": "9111111111", "code": "1234"}).get_json()["res"] == 0
    assert c.post("/api/resetPassword", json={"mobile": "9111111111", "code": "1234"}).get_json()["res"] == 0
    assert c.post("/api/sendBankOTP", json={"mobile": "9222222222"}).get_json()["res"] == 0
    assert c.post("/api/sendWithdrawOTP", json={"mobile": "9222222222"}).get_json()["res"] == 0


def test_api_call_authenticated_res_string_and_error_message(monkeypatch):
    import importlib
    app_mod = importlib.import_module("app")

    class _FakeResp:
        def __init__(self, data):
            self._data = data
            self.status_code = 200
            self.text = str(data)
        def json(self):
            return self._data

    calls = []
    class _FakeSession:
        def __init__(self):
            self.headers = {}
            self.cookies = type("C", (), {"set": lambda *a, **kw: None})()
        def post(self, url, params=None, timeout=10):
            calls.append(url)
            if url.endswith("/login"):
                return _FakeResp({"res": "1", "obj": {"token": "abc-token"}})
            return _FakeResp({"res": 1, "resMsg": "OK"})

    monkeypatch.setattr(app_mod.requests, "Session", _FakeSession)
    res = app_mod.api_call_authenticated(
        "https://example.com/user/login", {}, "https://example.com/user/changeWithdrawPsw", {}, max_retries=1, delay=0
    )
    assert res["res"] == 1
    assert len(calls) == 2

    class _FailLoginSession(_FakeSession):
        def post(self, url, params=None, timeout=10):
            return _FakeResp({"res": 0, "resMsg": "Wrong password"})

    monkeypatch.setattr(app_mod.requests, "Session", _FailLoginSession)
    res2 = app_mod.api_call_authenticated(
        "https://example.com/user/login", {}, "https://example.com/user/changeWithdrawPsw", {}, max_retries=2, delay=0
    )
    assert res2["res"] == 0
    assert res2["resMsg"] == "Wrong password"
