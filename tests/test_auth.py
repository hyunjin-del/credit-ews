"""로그인 기능 테스트입니다."""
import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from app.auth import LoginThrottle, parse_users


def make_app(tmp_path, **config):
    base = {"DEMO_MODE": True, "DART_API_KEY": "", "DATABASE_PATH": str(tmp_path / "demo.sqlite3"),
            "SITE_USERS": "hyunjin:pass-1234,friend:hello-5678", "ON_RENDER": False, "SECRET_KEY": "test"}
    base.update(config)
    app = create_app(base)
    app.config["TESTING"] = True
    return app


@pytest.fixture
def app(tmp_path):
    return make_app(tmp_path)


def login(client, username="hyunjin", password="pass-1234", next_url=None):
    data = {"username": username, "password": password}
    if next_url is not None:
        data["next"] = next_url
    return client.post("/login", data=data)


# ---------- 계정 목록 읽기 ----------
def test_parse_users_reads_pairs_and_skips_broken_items():
    users = parse_users(" a:1 , b:two:parts ,broken, :nopw, c: ,d:4")
    assert users == {"a": "1", "b": "two:parts", "d": "4"}
    assert parse_users("") == {}


# ---------- 로그인 전 ----------
def test_pages_redirect_to_login_when_signed_out(app):
    client = app.test_client()
    for path in ["/", "/?q=가상", "/company/99000002"]:
        res = client.get(path)
        assert res.status_code == 302
        assert "/login" in res.headers["Location"]
    assert "next=/company/99000002" in client.get("/company/99000002").headers["Location"]


def test_login_page_shows_only_form(app):
    html = app.test_client().get("/login").get_data(as_text=True)
    assert "로그인" in html and 'name="password"' in html
    assert "새벽건설" not in html and "데모 모드" not in html  # 로그인 전에는 내용이 안 보임
    assert 'name="robots" content="noindex' in html


def test_static_files_open_without_login(app):
    assert app.test_client().get("/static/style.css").status_code == 200


# ---------- 로그인 ----------
def test_wrong_password_is_rejected(app):
    client = app.test_client()
    res = login(client, password="wrong")
    assert res.status_code == 401
    assert "맞지 않습니다" in res.get_data(as_text=True)
    assert client.get("/").status_code == 302
    assert login(client, username="nobody").status_code == 401


def test_login_then_see_pages_and_logout(app):
    client = app.test_client()
    res = login(client, next_url="/company/99000002")
    assert res.status_code == 302 and res.headers["Location"].endswith("/company/99000002")
    html = client.get("/company/99000002").get_data(as_text=True)
    assert "새벽건설(가상)" in html and "hyunjin 님" in html and "로그아웃" in html
    client.post("/logout")
    assert client.get("/").status_code == 302


def test_each_account_works(app):
    client = app.test_client()
    assert login(client, "friend", "hello-5678").status_code == 302
    assert client.get("/").status_code == 200


def test_hashed_password_works(tmp_path):
    app = make_app(tmp_path, SITE_USERS="boss:" + generate_password_hash("s3cret!"))
    client = app.test_client()
    assert login(client, "boss", "wrong").status_code == 401
    assert login(client, "boss", "s3cret!").status_code == 302


def test_next_cannot_send_users_to_another_site(app):
    for bad in ["https://evil.example", "//evil.example", "/\\evil.example"]:
        res = login(app.test_client(), next_url=bad)
        assert res.headers["Location"] in ("/", "http://localhost/")


def test_removed_account_is_signed_out(app):
    client = app.test_client()
    login(client)
    app.extensions["users"].pop("hyunjin")
    assert client.get("/").status_code == 302


# ---------- 무작위 대입 막기 ----------
def test_too_many_failures_lock_the_account(app):
    client = app.test_client()
    for _ in range(5):
        assert login(client, password="wrong").status_code == 401
    res = login(client)  # 맞는 비밀번호여도 잠시 막힘
    assert res.status_code == 429 and "잠시 막았습니다" in res.get_data(as_text=True)


def test_throttle_unlocks_after_time_passes():
    now = [1000.0]
    throttle = LoginThrottle(max_failures=2, lock_seconds=60, clock=lambda: now[0])
    throttle.fail("user:a")
    assert throttle.locked_for("user:a") == 0
    throttle.fail("user:a")
    assert throttle.locked_for("user:a") > 0
    now[0] += 61
    assert throttle.locked_for("user:a") == 0


# ---------- 로그인이 꺼지는/켜지는 조건 ----------
def test_no_accounts_locally_means_no_login(tmp_path):
    app = make_app(tmp_path, SITE_USERS="")
    assert app.config["LOGIN_REQUIRED"] is False
    client = app.test_client()
    assert client.get("/").status_code == 200
    assert client.get("/login").status_code == 302  # 로그인 화면이 필요 없으니 첫 화면으로


def test_render_without_accounts_stays_closed(tmp_path):
    app = make_app(tmp_path, SITE_USERS="", ON_RENDER=True)
    client = app.test_client()
    assert client.get("/").status_code == 302
    html = client.get("/login").get_data(as_text=True)
    assert "계정이 설정되지 않았습니다" in html
    assert login(client, "", "").status_code == 401


def test_live_index_shows_real_examples(tmp_path, fake_client):
    app = make_app(tmp_path, DEMO_MODE=False, DART_API_KEY="k", DART_CLIENT=fake_client,
                   DATABASE_PATH=str(tmp_path / "live.sqlite3"))
    client = app.test_client()
    login(client)
    html = client.get("/").get_data(as_text=True)
    assert "삼성전자" in html and "새벽건설" not in html
