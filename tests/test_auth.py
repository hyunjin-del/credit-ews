"""로그인·가입 신청·관리자 승인 테스트입니다."""
import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from app.auth import LoginThrottle, parse_users
from app.user_store import SqliteBackend, UserStore, UserStoreError


def make_app(tmp_path, **config):
    base = {"DEMO_MODE": True, "DART_API_KEY": "", "DATABASE_PATH": str(tmp_path / "demo.sqlite3"),
            "SITE_USERS": "hyunjin:pass-1234,friend:hello-5678", "ON_RENDER": False, "SECRET_KEY": "test",
            "DATABASE_URL": "", "USERS_DB_PATH": str(tmp_path / "users.sqlite3")}
    base.update(config)
    app = create_app(base)
    app.config["TESTING"] = True
    return app


@pytest.fixture
def app(tmp_path):
    return make_app(tmp_path)


def post(client, path, data=None, token="t"):
    """CSRF 토큰을 넣어 POST 합니다(실제 화면은 숨은 칸으로 자동으로 넣음)."""
    with client.session_transaction() as s:
        s["csrf"] = "t"
    return client.post(path, data={**(data or {}), "csrf_token": token})


def login(client, username="hyunjin", password="pass-1234", next_url=None):
    data = {"username": username, "password": password}
    if next_url is not None:
        data["next"] = next_url
    return post(client, "/login", data)


GOOD_SIGNUP = {"username": "kim_rm", "password": "longpass99", "password2": "longpass99",
               "name": "김심사", "org": "가상은행 여신심사부", "purpose": "기업 분석 공부", "agree": "yes"}


def signup(client, **changes):
    return post(client, "/signup", {**GOOD_SIGNUP, **changes})


def admin_client(app):
    client = app.test_client()
    login(client)
    return client


# ---------- 계정 목록 읽기 ----------
def test_parse_users_reads_pairs_and_skips_broken_items():
    users = parse_users(" a:1 , b:two:parts ,broken, :nopw, c: ,d:4")
    assert users == {"a": "1", "b": "two:parts", "d": "4"}
    assert parse_users("") == {}


# ---------- 로그인 전 ----------
def test_pages_redirect_to_login_when_signed_out(app):
    client = app.test_client()
    for path in ["/", "/?q=가상", "/company/99000002", "/admin/users"]:
        res = client.get(path)
        assert res.status_code == 302
        assert "/login" in res.headers["Location"]
    assert "next=/company/99000002" in client.get("/company/99000002").headers["Location"]


def test_login_page_shows_only_form_and_signup_link(app):
    html = app.test_client().get("/login").get_data(as_text=True)
    assert "로그인" in html and 'name="password"' in html and "가입 신청하기" in html
    assert 'name="csrf_token"' in html
    assert "새벽건설" not in html and "데모 모드" not in html  # 로그인 전에는 내용이 안 보임
    assert 'name="robots" content="noindex' in html


def test_static_files_open_without_login(app):
    assert app.test_client().get("/static/style.css").status_code == 200


def test_post_without_csrf_token_is_refused(app):
    client = app.test_client()
    client.get("/login")
    res = post(client, "/login", {"username": "hyunjin", "password": "pass-1234"}, token="forged")
    assert res.status_code == 400 and "새로고침" in res.get_data(as_text=True)
    assert client.get("/").status_code == 302


# ---------- 관리자 로그인 ----------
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
    assert "회원 관리" in html  # 관리자에게만 보이는 메뉴
    post(client, "/logout")
    assert client.get("/").status_code == 302


def test_each_admin_account_works(app):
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


def test_removed_admin_is_signed_out(app):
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


# ---------- 가입 신청 ----------
def test_signup_page_has_privacy_notice(app):
    html = app.test_client().get("/signup").get_data(as_text=True)
    assert "가입 신청" in html and "개인정보 수집·이용" in html and 'name="agree"' in html


def test_signup_creates_pending_member_with_hashed_password(app):
    res = signup(app.test_client())
    assert res.status_code == 200 and "신청이 접수되었습니다" in res.get_data(as_text=True)
    row = app.extensions["user_store"].get("kim_rm")
    assert row["status"] == "pending" and row["name"] == "김심사"
    assert row["password_hash"].startswith(("scrypt:", "pbkdf2:")) and "longpass99" not in row["password_hash"]


@pytest.mark.parametrize("changes, message", [
    ({"username": "ab"}, "4~20자"),
    ({"username": "Kim RM!"}, "4~20자"),
    ({"username": "hyunjin"}, "이미 사용 중"),            # 관리자 아이디와 같음
    ({"password": "short", "password2": "short"}, "8자 이상"),
    ({"password2": "different99"}, "일치하지 않습니다"),
    ({"password": "kim_rm", "password2": "kim_rm"}, "8자 이상"),
    ({"name": ""}, "이름"),
    ({"purpose": ""}, "이용 목적"),
    ({"agree": ""}, "동의해야"),
])
def test_signup_validation(app, changes, message):
    res = signup(app.test_client(), **changes)
    assert res.status_code == 400 and message in res.get_data(as_text=True)
    assert app.extensions["user_store"].count("pending") == 0


def test_signup_password_must_differ_from_username(app):
    res = signup(app.test_client(), username="longpass99")
    assert res.status_code == 400 and "아이디와 다르게" in res.get_data(as_text=True)


def test_signup_duplicate_username_is_refused(app):
    signup(app.test_client())
    res = signup(app.test_client(), name="다른사람")
    assert res.status_code == 400 and "이미 사용 중" in res.get_data(as_text=True)
    assert app.extensions["user_store"].get("kim_rm")["name"] == "김심사"


def test_signup_is_limited_per_address(app):
    client = app.test_client()
    for i in range(3):
        assert signup(client, username=f"user_{i}x").status_code == 200
    res = signup(client, username="user_9x")
    assert res.status_code == 400 and "너무 많습니다" in res.get_data(as_text=True)


def test_signup_closed_on_render_without_database(tmp_path):
    app = make_app(tmp_path, ON_RENDER=True)  # DATABASE_URL 없음 → 재시작 때 지워지는 저장소
    res = app.test_client().get("/signup")
    assert res.status_code == 503 and "받을 수 없습니다" in res.get_data(as_text=True)


# ---------- 승인 전·후 로그인 ----------
def test_pending_member_cannot_log_in_but_sees_why(app):
    client = app.test_client()
    signup(client)
    res = login(client, "kim_rm", "longpass99")
    assert res.status_code == 403 and "승인을 기다리는 중" in res.get_data(as_text=True)
    assert login(client, "kim_rm", "wrongpass").status_code == 401  # 비밀번호가 틀리면 상태를 알려 주지 않음
    assert client.get("/").status_code == 302


def test_admin_approves_then_member_can_use_site(app):
    signup(app.test_client())
    admin = admin_client(app)
    page = admin.get("/admin/users").get_data(as_text=True)
    assert "kim_rm" in page and "김심사" in page and "가상은행 여신심사부" in page
    assert 'class="pending-badge">1<' in page

    res = post(admin, "/admin/users/kim_rm/approve")
    assert res.status_code == 302
    assert "승인했습니다" in admin.get("/admin/users").get_data(as_text=True)
    row = app.extensions["user_store"].get("kim_rm")
    assert row["status"] == "approved" and row["decided_by"] == "hyunjin"

    member = app.test_client()
    assert login(member, "KIM_RM", "longpass99").status_code == 302  # 아이디 대소문자 무관
    html = member.get("/company/99000002").get_data(as_text=True)
    assert "새벽건설(가상)" in html and "kim_rm 님" in html
    assert "회원 관리" not in html
    assert member.get("/admin/users").status_code == 403
    assert post(member, "/admin/users/kim_rm/approve").status_code == 403


def test_suspend_signs_member_out_immediately(app):
    signup(app.test_client())
    admin = admin_client(app)
    post(admin, "/admin/users/kim_rm/approve")
    member = app.test_client()
    login(member, "kim_rm", "longpass99")
    assert member.get("/").status_code == 200

    post(admin, "/admin/users/kim_rm/suspend")
    assert member.get("/").status_code == 302  # 바로 로그인이 풀림
    res = login(member, "kim_rm", "longpass99")
    assert res.status_code == 403 and "이용이 중지된" in res.get_data(as_text=True)

    post(admin, "/admin/users/kim_rm/restore")
    assert login(member, "kim_rm", "longpass99").status_code == 302

    post(admin, "/admin/users/kim_rm/suspend")
    post(admin, "/admin/users/kim_rm/delete")
    assert app.extensions["user_store"].get("kim_rm") is None


def test_reject_deletes_application(app):
    signup(app.test_client())
    admin = admin_client(app)
    post(admin, "/admin/users/kim_rm/reject")
    assert app.extensions["user_store"].get("kim_rm") is None
    assert signup(app.test_client()).status_code == 200  # 다시 신청 가능


def test_actions_only_from_the_right_state(app):
    signup(app.test_client())
    admin = admin_client(app)
    post(admin, "/admin/users/kim_rm/delete")  # 승인 대기 상태에서는 '삭제' 대신 '거절'만
    assert app.extensions["user_store"].get("kim_rm") is not None
    assert "이미 처리되었거나" in admin.get("/admin/users").get_data(as_text=True)
    assert post(admin, "/admin/users/kim_rm/hack").status_code == 404


def test_member_named_like_new_admin_does_not_become_admin(app):
    signup(app.test_client())
    admin = admin_client(app)
    post(admin, "/admin/users/kim_rm/approve")
    member = app.test_client()
    login(member, "kim_rm", "longpass99")
    app.extensions["users"]["kim_rm"] = "other-password"  # 나중에 같은 이름의 관리자 계정이 생겨도
    assert member.get("/admin/users").status_code == 403


# ---------- 저장소 고장 ----------
class BrokenBackend:
    def run(self, sql, params=()):
        raise OSError("connection refused")


def test_store_errors_are_reported_and_admins_still_work(tmp_path):
    app = make_app(tmp_path, USER_STORE=UserStore(BrokenBackend()))
    client = app.test_client()
    res = login(client, "someone", "whatever1")
    assert res.status_code == 503 and "연결하지 못했습니다" in res.get_data(as_text=True)
    assert signup(client).status_code == 400
    admin = admin_client(app)  # 관리자(SITE_USERS)는 DB가 고장나도 들어갈 수 있음
    assert admin.get("/").status_code == 200
    assert "연결하지 못했습니다" in admin.get("/admin/users").get_data(as_text=True)


def test_store_wraps_backend_errors(tmp_path):
    with pytest.raises(UserStoreError):
        UserStore(BrokenBackend()).get("x")
    store = UserStore(SqliteBackend(str(tmp_path / "u.sqlite3")))
    assert store.create("abcd", "h", "이름") is True
    assert store.create("abcd", "h2", "다른이름") is False
    assert store.count("pending") == 1 and store.list("pending")[0]["name"] == "이름"
    assert store.set_status("abcd", "approved", "boss") and store.get("abcd")["decided_by"] == "boss"
    assert store.delete("abcd") and not store.delete("abcd")


# ---------- 로그인이 꺼지는/켜지는 조건 ----------
def test_no_accounts_locally_means_no_login(tmp_path):
    app = make_app(tmp_path, SITE_USERS="")
    assert app.config["LOGIN_REQUIRED"] is False
    client = app.test_client()
    assert client.get("/").status_code == 200
    assert client.get("/login").status_code == 302  # 로그인 화면이 필요 없으니 첫 화면으로
    assert client.get("/signup").status_code == 302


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
    html = client.get("/companies").get_data(as_text=True)
    assert "삼성전자" in html and "새벽건설" not in html
