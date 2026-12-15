"""관심 기관(저축은행·신협·농협·새마을금고) 담기와 매일 점검 알림 테스트."""
import pytest

from app import coop, create_app, inst_watch
from tests.conftest import NO_LOGIN, FakeDartClient
from tests.test_coop import FakeSession, cu_month
from tests.test_mg import JEJU, distressed


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(coop, "quarters_before", lambda today, n: ["202609", "202606", "202603"])
    months = {"202606": cu_month("202606"), "202603": cu_month("202603")}
    client = coop.CoopClient("secret", session=FakeSession(months))
    app = create_app({"DEMO_MODE": False, "DART_API_KEY": "k", "DART_CLIENT": FakeDartClient(),
                      "DATABASE_PATH": str(tmp_path / "c.sqlite3"), "USERS_DB_PATH": str(tmp_path / "u.sqlite3"),
                      "DATABASE_URL": "", "COOP_CLIENT": client, "MONITOR_SYNC": True, **NO_LOGIN})
    app.config["TESTING"] = True
    return app, months


def token(c):
    c.get("/mg")  # 붙여 넣기 칸이 있어 CSRF 값이 세션에 생김
    with c.session_transaction() as s:
        return s["csrf"]


def star(c, key, action="add"):
    return c.post(f"/watchlist/{key}", data={"action": action, "csrf_token": token(c)},
                  headers={"X-Requested-With": "fetch"})


def run_monitor(c):
    assert c.post("/monitor/run", data={"csrf_token": token(c)}).status_code == 302


def test_keys():
    assert inst_watch.is_inst_key("cu:00106569130") and inst_watch.is_inst_key("sb:0100")
    assert inst_watch.is_inst_key("mg:제주새마을금고")
    assert not inst_watch.is_inst_key("00126380") and not inst_watch.is_inst_key("cu:../x")
    assert not inst_watch.is_inst_key("zz:1") and not inst_watch.is_inst_key("mg:a/b")


def test_star_institution_and_list(setup):
    app, _ = setup
    c = app.test_client()
    page = c.get("/fi/cu").get_data(as_text=True)
    assert 'data-corp="cu:009999"' in page  # 목록에 별
    res = star(c, "cu:009999")
    assert res.status_code == 200 and res.get_json()["watched"] and "정락신협" in res.get_json()["message"]
    wl = c.get("/watchlist").get_data(as_text=True)
    assert "정락신협" in wl and "서민금융기관" in wl and "/fi/go/cu:009999" in wl and "주의" in wl
    go = c.get("/fi/go/cu:009999")
    assert go.status_code == 302 and go.headers["Location"].endswith("/fi/cu/009999")
    assert 'class="star star-lg on"' in c.get("/fi/cu/009999").get_data(as_text=True)
    assert star(c, "cu:009999", "remove").get_json()["watched"] is False


def test_star_unknown_institution_is_refused(setup):
    app, _ = setup
    res = star(app.test_client(), "cu:123")
    assert res.status_code == 409 and "찾지 못했습니다" in res.get_json()["message"]


def test_monitor_alerts_when_new_data_worse(setup):
    app, months = setup
    c = app.test_client()
    star(c, "cu:009999")
    run_monitor(c)  # 처음은 기준만
    assert app.extensions["monitor_store"].events(None) == []
    # 9월말 자료가 새로 나왔는데 정락신협이 자본잠식·충당금 미달로 나빠짐
    titles, tables = cu_month("202609")
    for t in tables:
        for item in t:
            if item["fncoCd"] == "009999":
                name = item.get("cdlSdnsItemCdNm") or item.get("pfbtItemCdNm") or ""
                if name == "자기자본(말잔)":
                    item["pfbtItemValCtt"] = "-500000000"
                if name.startswith("대손충당금 적립비율"):
                    item["cdlSdnsItemValCtt"] = "80"
    months["202609"] = (titles, tables)
    app.extensions["service"].db.cache_delete_prefix("coop:")
    run_monitor(c)
    events = app.extensions["monitor_store"].events(None)
    kinds = {e["kind"] for e in events}
    assert "grade_worse" in kinds and kinds & {"new", "worse"}
    assert any("2026년 9월말 자료 반영" in (e["detail"] or "") for e in events)
    assert all(e["corp_name"] == "정락신협 (신협)" for e in events)
    feed = c.get("/monitor").get_data(as_text=True)
    assert "정락신협" in feed and "/fi/go/cu:009999" in feed
    assert "위험" in c.get("/watchlist").get_data(as_text=True)


def test_mg_watch_and_new_disclosure(setup):
    app, _ = setup
    c = app.test_client()
    c.post("/mg", data={"text": JEJU, "csrf_token": token(c)})
    assert star(c, "mg:제주새마을금고").get_json()["watched"]
    run_monitor(c)
    later = distressed().replace("가락새마을금고\n공시 담당자", "제주새마을금고\n공시 담당자")
    later = later.replace("결산기준일 (2026년 06월 30일)", "결산기준일 (2026년 12월 31일)")
    c.post("/mg", data={"text": later, "csrf_token": token(c)})
    run_monitor(c)
    events = app.extensions["monitor_store"].events(None)
    assert any(e["kind"] == "grade_worse" and "정상 → 위험" in e["title"] for e in events)
    assert any("2026년 12월말 자료 반영" in (e["detail"] or "") for e in events)
    go = c.get("/fi/go/mg:제주새마을금고")
    assert go.status_code == 302 and "/mg/" in go.headers["Location"]


def test_institution_error_does_not_stop_run(setup):
    app, _ = setup
    c = app.test_client()
    star(c, "cu:009999")
    app.extensions["watch_store"].add("local", {"corp_code": "agri:0010", "corp_name": "없는농협", "stock_code": "농협"})
    run_monitor(c)
    run = app.extensions["monitor_store"].runs()[0]
    assert run["status"] == "done" and run["checked"] == 1 and any("없는농협" in e for e in run["errors"])
