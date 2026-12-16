"""관심기업(★)과 왼쪽 메뉴 테스트."""
import pytest

from app.user_store import UserStoreError
from app.watchlist import MAX_ITEMS, WatchStore
from tests.test_auth import GOOD_SIGNUP, login, make_app, post

HANBIT, SAEBYEOK = "99000001", "99000002"  # 데모 가상 회사(정상, 위험)


@pytest.fixture
def app(tmp_path):
    return make_app(tmp_path)


def admin(app, user="hyunjin", password="pass-1234"):
    client = app.test_client()
    login(client, user, password)
    return client


def star(client, code, action="add", next_url=None, fetch=False):
    data = {"action": action, **({"next": next_url} if next_url else {})}
    with client.session_transaction() as s:
        s["csrf"] = "t"
    headers = {"X-Requested-With": "fetch"} if fetch else {}
    return client.post(f"/watchlist/{code}", data={**data, "csrf_token": "t"}, headers=headers)


def store(app) -> WatchStore:
    return app.extensions["watch_store"]


# ---------------------------------------------------------------- 저장소
def test_store_add_remove_and_sort(app):
    s = store(app)
    assert s.add("admin:a", {"corp_code": "1", "corp_name": "나래"})
    assert not s.add("admin:a", {"corp_code": "1", "corp_name": "나래"})  # 이미 있음
    s.add("admin:a", {"corp_code": "2", "corp_name": "가람"})
    s.add("admin:b", {"corp_code": "3", "corp_name": "다솜"})
    assert s.codes("admin:a") == {"1", "2"} and s.count("admin:b") == 1
    assert [r["corp_name"] for r in s.items("admin:a", "name")] == ["가람", "나래"]
    s.record_grade("1", {"label": "위험", "level": 4})
    assert [r["corp_name"] for r in s.items("admin:a", "risk")] == ["나래", "가람"]
    assert s.remove("admin:a", "1") and not s.remove("admin:a", "1")
    assert s.codes("admin:a") == {"2"}


def test_store_keeps_previous_grade_when_it_changes(app):
    s = store(app)
    s.add("admin:a", {"corp_code": "1", "corp_name": "나래"})
    s.add("member:b", {"corp_code": "1", "corp_name": "나래"})
    s.record_grade("1", {"label": "관심", "level": 2})
    row = s.items("admin:a")[0]
    assert row["grade_label"] == "관심" and row["prev_grade_label"] is None
    s.record_grade("1", {"label": "관심", "level": 2})  # 그대로면 이전 등급 없음
    assert s.items("admin:a")[0]["prev_grade_label"] is None
    s.record_grade("1", {"label": "주의", "level": 3})
    for owner in ("admin:a", "member:b"):  # 같은 회사를 담은 모든 사람에게 반영
        row = s.items(owner)[0]
        assert (row["prev_grade_label"], row["grade_label"], row["grade_level"]) == ("관심", "주의", 3)
        assert row["grade_changed_at"]


def test_store_limit(app, monkeypatch):
    monkeypatch.setattr("app.watchlist.MAX_ITEMS", 2)
    s = store(app)
    s.add("x", {"corp_code": "1", "corp_name": "a"})
    s.add("x", {"corp_code": "2", "corp_name": "b"})
    with pytest.raises(ValueError):
        s.add("x", {"corp_code": "3", "corp_name": "c"})
    assert MAX_ITEMS == 200


# ---------------------------------------------------------------- 별 누르기
def test_search_results_show_stars(app):
    client = admin(app)
    page = client.get("/companies?q=한빛").get_data(as_text=True)
    assert 'class="star-form"' in page and f'data-corp="{HANBIT}"' in page and "관심기업에 담기" in page
    star(client, HANBIT)
    page = client.get("/companies?q=한빛").get_data(as_text=True)
    assert 'class="star on"' in page and "관심기업에서 빼기" in page


def test_star_without_javascript_redirects_back(app):
    client = admin(app)
    resp = star(client, HANBIT, next_url="/?q=한빛")
    assert resp.status_code == 302 and "/?q=" in resp.headers["Location"]
    page = client.get("/watchlist").get_data(as_text=True)
    assert "한빛정밀" in page and "관심기업에 담았습니다" in page


def test_star_with_fetch_returns_json(app):
    client = admin(app)
    data = star(client, SAEBYEOK, fetch=True).get_json()
    assert data == {"ok": True, "watched": True, "count": 1, "message": data["message"]}
    data = star(client, SAEBYEOK, "remove", fetch=True).get_json()
    assert data["ok"] and not data["watched"] and data["count"] == 0


def test_each_person_has_own_list(app):
    me, friend = admin(app), admin(app, "friend", "hello-5678")
    star(me, HANBIT)
    assert "한빛정밀" in me.get("/watchlist").get_data(as_text=True)
    assert "아직 담은 회사가 없습니다" in friend.get("/watchlist").get_data(as_text=True)


def test_admin_and_member_with_same_name_do_not_share(app):
    store(app).add("member:hyunjin", {"corp_code": HANBIT, "corp_name": "한빛정밀"})
    assert "아직 담은 회사가 없습니다" in admin(app).get("/watchlist").get_data(as_text=True)


def test_star_needs_csrf_and_valid_input(app):
    client = admin(app)
    assert client.post(f"/watchlist/{HANBIT}", data={"action": "add"}).status_code == 400
    assert star(client, "12ab", fetch=True).status_code in (400, 404)
    assert star(client, HANBIT, action="flip").status_code == 400
    assert star(client, "88888888").status_code == 404  # 없는 회사


def test_signed_out_cannot_star(app):
    resp = star(app.test_client(), HANBIT)
    assert resp.status_code == 302 and "/login" in resp.headers["Location"]


def test_company_page_star_records_grade(app):
    client = admin(app)
    page = client.get(f"/company/{SAEBYEOK}").get_data(as_text=True)
    assert 'class="star star-lg"' in page
    star(client, SAEBYEOK, next_url=f"/company/{SAEBYEOK}")  # 기업 화면에서 담으면 등급도 바로
    page = client.get("/watchlist").get_data(as_text=True)
    assert "위험" in page and "확인" in page and "아직 확인 전" not in page
    assert 'class="star star-lg on"' in client.get(f"/company/{SAEBYEOK}").get_data(as_text=True)


def test_grade_filled_when_company_page_opened(app):
    client = admin(app)
    star(client, HANBIT, next_url="/?q=한빛")  # 검색 결과에서 담으면 등급은 아직
    assert "아직 확인 전" in client.get("/watchlist").get_data(as_text=True)
    client.get(f"/company/{HANBIT}")
    page = client.get("/watchlist").get_data(as_text=True)
    assert "아직 확인 전" not in page and "정상" in page


def test_watchlist_shows_grade_change(app):
    client = admin(app)
    star(client, HANBIT)
    store(app).record_grade(HANBIT, {"label": "관심", "level": 2})
    store(app).record_grade(HANBIT, {"label": "위험", "level": 4})
    page = client.get("/watchlist?sort=risk").get_data(as_text=True)
    assert "관심 → 위험 ▲" in page and "change-up" in page


def test_store_error_is_reported(app, monkeypatch):
    client = admin(app)

    def broken(*a, **k):
        raise UserStoreError("회원 정보 저장소 오류: OperationalError")
    monkeypatch.setattr(store(app), "_run", broken)
    assert "관심기업을 불러오지 못했습니다" in client.get("/watchlist").get_data(as_text=True)
    resp = star(client, HANBIT, fetch=True)
    assert resp.status_code == 409 and not resp.get_json()["ok"]
    assert client.get("/companies?q=한빛").status_code == 200  # 별은 비어 보여도 검색은 됨


def test_local_without_login_uses_one_list(tmp_path):
    app = make_app(tmp_path, SITE_USERS="")
    client = app.test_client()
    star(client, HANBIT)
    assert store(app).codes("local") == {HANBIT}
    assert "한빛정밀" in client.get("/watchlist").get_data(as_text=True)


# ---------------------------------------------------------------- 왼쪽 메뉴
def test_sidebar_menu_and_topbar(app):
    client = admin(app)
    page = client.get("/watchlist").get_data(as_text=True)
    for label in ("기업 검색", "관심기업", "기업리스크 보고서", "등급 검증"):
        assert f'title="{label}"' in page
    assert 'id="side-toggle"' in page and 'aria-label="메뉴 접기"' in page
    assert 'class="side-link active" href="/watchlist"' in page
    topbar = page.split('<div class="shell">')[0]
    assert "데이터 관리" in topbar and "회원 관리" in topbar and "로그아웃" in topbar
    assert "등급 검증" not in topbar and "기업리스크 보고서" not in topbar


def test_sidebar_count_and_active_item(app):
    client = admin(app)
    star(client, HANBIT)
    page = client.get("/reports").get_data(as_text=True)
    assert 'id="watch-count" >1<' in page or 'id="watch-count">1<' in page
    assert 'class="side-link active" href="/reports"' in page
    assert 'class="side-link active" href="/companies"' in client.get(f"/company/{HANBIT}").get_data(as_text=True)
    # 첫 화면('/')은 서민금융기관 건전성, 메뉴 맨 위
    home = client.get("/").get_data(as_text=True)
    assert 'class="side-link active" href="/fi"' in home and "서민금융기관 건전성" in home
    nav = home.split('id="side-links"')[1]
    assert nav.index('href="/fi"') < nav.index('href="/companies"')


def test_login_page_has_no_sidebar(app):
    page = app.test_client().get("/login").get_data(as_text=True)
    assert "sidenav" not in page and "side-toggle" not in page


def test_member_sees_sidebar_without_admin_links(app):
    client = app.test_client()
    post(client, "/signup", GOOD_SIGNUP)
    app.extensions["user_store"].set_status("kim_rm", "approved", "hyunjin")
    login(client, "kim_rm", "longpass99")
    page = client.get("/").get_data(as_text=True)
    assert 'title="관심기업"' in page and "데이터 관리" not in page
    star(client, HANBIT)
    assert store(app).codes("member:kim_rm") == {HANBIT}
