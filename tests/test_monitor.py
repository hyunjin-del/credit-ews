"""관심기업 모니터링(경보 피드) 테스트."""
import pytest

from app import monitor as mon
from app.dart_client import DartError
from app.early_warning import CAUTION, OK, UNKNOWN, WARN
from tests.conftest import FakeDartClient, make_rows
from tests.test_risk_report import make_app

CORP = "00126380"  # 가짜 DART의 '테스트전자'


class LiveClient(FakeDartClient):
    """공시·재무제표를 테스트 중에 바꿀 수 있는 가짜 DART."""

    def __init__(self):
        super().__init__()
        self.extra = []
        self.fs_2025 = make_rows(1_200 * 10**8, 120 * 10**8, 500 * 10**8, 1_000 * 10**8)
        self.fail_filings = None

    def list_filings(self, corp_code, begin, end):
        if self.fail_filings:
            raise DartError(self.fail_filings)
        return super().list_filings(corp_code, begin, end) + self.extra

    def get_financial_statements(self, corp_code, year, report="annual", fs_div="CFS"):
        if fs_div == "CFS" and year == 2025:
            return self.fs_2025
        return super().get_financial_statements(corp_code, year, report, fs_div)

    def add_filing(self, rcept_no, title, date="20261201"):
        self.extra.append({"rcept_dt": date, "report_nm": title, "flr_nm": "테스트전자", "rcept_no": rcept_no})


@pytest.fixture
def client_fake():
    return LiveClient()


@pytest.fixture
def app(tmp_path, client_fake):
    return make_app(tmp_path, client_fake, MONITOR_SYNC=True, MONITOR_TOKEN="secret-token")


def admin(app):
    c = app.test_client()
    with c.session_transaction() as s:
        s["csrf"] = "t"
    c.post("/login", data={"username": "boss", "password": "pw-12345", "csrf_token": "t"})
    return c


def post(c, path, data=None):
    with c.session_transaction() as s:
        s["csrf"] = "t"
    return c.post(path, data={**(data or {}), "csrf_token": "t"})


def watch(app, owner="admin:boss"):
    app.extensions["service"].ensure_corp_codes()
    app.extensions["watch_store"].add(owner, {"corp_code": CORP, "corp_name": "테스트전자"})


def run(app):
    with app.test_request_context():
        mon.start("테스트")
    return app.extensions["monitor_store"]


# ---------------------------------------------------------------- 비교 규칙
def state(grade=("정상", 1), **rules):
    return {"grade": {"label": grade[0], "level": grade[1]}, "filings": [],
            "rules": {rid: {"status": st, "title": rid, "category": "공시", "detail": "d", "evidence": ev}
                      for rid, (st, ev) in rules.items()}}


class R:  # overview['rules'] 흉내
    def __init__(self, rid, evidence=()):
        self.rule_id, self.evidence = rid, [{"rcept_no": n, "label": f"공시 {n}", "url": f"u/{n}"} for n in evidence]


def ov(*rules, reasons=()):
    return {"rules": list(rules), "grade": {"reasons": list(reasons)}}


@pytest.mark.parametrize("before, after, kind", [
    (OK, CAUTION, "new"), (UNKNOWN, WARN, "new"), (CAUTION, WARN, "worse"),
    (WARN, CAUTION, "eased"), (WARN, OK, "cleared"), (CAUTION, OK, "cleared"),
])
def test_diff_status_changes(before, after, kind):
    events = mon.diff(state(R1=(before, [])), state(R1=(after, [])), ov(R("R1")))
    assert [e["kind"] for e in events] == [kind]
    assert events[0]["before"] == before and events[0]["after"] == after


def test_diff_ignores_unchanged_and_unknown():
    assert mon.diff(state(R1=(CAUTION, ["1"])), state(R1=(CAUTION, ["1"])), ov(R("R1", ["1"]))) == []
    assert mon.diff(state(R1=(WARN, [])), state(R1=(UNKNOWN, [])), ov(R("R1"))) == []  # 확인 불가 ≠ 해소
    assert mon.diff(state(R1=(OK, [])), state(R1=(OK, [])), ov(R("R1"))) == []


def test_diff_new_evidence_on_same_alert():
    events = mon.diff(state(R9=(CAUTION, ["1"])), state(R9=(CAUTION, ["1", "2"])), ov(R("R9", ["1", "2"])))
    assert events[0]["kind"] == "added" and events[0]["filings"] == [{"label": "공시 2", "url": "u/2"}]


def test_diff_grade_change():
    events = mon.diff(state(("관심", 2)), state(("위험", 4)), ov(reasons=["[즉시 위험] 부실"]))
    assert events[0]["kind"] == "grade_worse" and events[0]["title"] == "위험 등급 관심 → 위험"
    assert mon.diff(state(("주의", 3)), state(("정상", 1)), ov())[0]["kind"] == "grade_better"


def test_merge_keeps_previous_on_unknown():
    merged = mon.merge({**state(R1=(WARN, ["1"]), R2=(OK, [])), "rules_version": "v"},
                       {**state(R1=(UNKNOWN, []), R2=(CAUTION, [])), "rules_version": "v"})
    assert merged["rules"]["R1"]["status"] == WARN and merged["rules"]["R2"]["status"] == CAUTION


# ---------------------------------------------------------------- 실제 점검 흐름
def test_first_run_is_baseline_then_changes_are_reported(app, client_fake):
    watch(app)
    store = run(app)
    assert store.runs()[0]["status"] == "done" and store.runs()[0]["checked"] == 1
    assert store.events(None) == []  # 처음엔 기준 상태만
    assert store.get_state(CORP)["grade"]["label"]

    client_fake.add_filing("20261201000999", "소송등의제기")
    run(app)
    events = store.events(None)
    rule_events = [e for e in events if e["rule_id"]]
    assert [(e["kind"], e["rule_id"]) for e in rule_events] == [("new", "R9")]
    assert rule_events[0]["filings"][0]["url"].endswith("20261201000999")
    assert {e["kind"] for e in events} <= {"new", "grade_worse"}  # 소송 1건으로 등급도 오를 수 있음
    n = len(events)

    run(app)  # 같은 경보는 한 번만
    assert len(store.events(None)) == n

    client_fake.add_filing("20261202000001", "소송등의제기", "20261202")
    run(app)
    assert store.events(None)[0]["kind"] == "added"

    client_fake.add_filing("20261203000001", "회생절차개시신청", "20261203")
    run(app)
    latest = store.events(None)[:2]
    assert {e["kind"] for e in latest} == {"grade_worse", "worse"}
    assert any(e["after_status"] == "위험" for e in latest)
    row = app.extensions["watch_store"].items("admin:boss")[0]
    assert row["grade_label"] == "위험"  # 관심기업 목록 등급도 갱신


def test_new_annual_report_refreshes_financials(app, client_fake):
    watch(app)
    store = run(app)
    # 2025년 재무제표가 정정되어 완전자본잠식으로 바뀌고, 새 사업보고서가 나옴
    client_fake.fs_2025 = make_rows(1_200 * 10**8, -300 * 10**8, 900 * 10**8, -100 * 10**8)
    run(app)
    assert not any(e["rule_id"] == "R1" for e in store.events(None))  # 새 보고서가 없으면 저장분 그대로
    client_fake.add_filing("20261205000001", "[기재정정]사업보고서 (2025.12)", "20261205")
    run(app)
    assert any(e["rule_id"] == "R1" and e["after_status"] == WARN for e in store.events(None))


def test_partial_data_error_skips_company(app, client_fake):
    watch(app)
    store = run(app)
    before = store.get_state(CORP)
    client_fake.fail_filings = "800"  # 점검 중 → FATAL
    run(app)
    r = store.runs()[0]
    assert r["status"] == "failed" and "DART" in r["error"]
    client_fake.fail_filings = "100"  # 일반 오류 → 그 회사만 건너뜀
    run(app)
    r = store.runs()[0]
    assert r["status"] == "done" and r["checked"] == 0 and r["errors"]
    assert store.get_state(CORP) == before and store.events(None) == []


def test_only_one_run_at_a_time(app):
    store = app.extensions["monitor_store"]
    store.start_run("a")
    with pytest.raises(mon.AlreadyRunning):
        store.start_run("b")
    store.clock = lambda: 10**12  # 30분 넘게 '점검 중'이면 중단된 것으로 봄
    assert store.start_run("c")


# ---------------------------------------------------------------- 화면·권한
def test_feed_page_and_unseen_badge(app, client_fake):
    watch(app)
    run(app)
    client_fake.add_filing("20261201000999", "소송등의제기")
    run(app)
    c = admin(app)
    home = c.get("/").get_data(as_text=True)
    n = len(app.extensions["monitor_store"].events(None))
    assert 'title="경보 피드"' in home and f'id="alert-count" >{n}<' in home
    page = c.get("/monitor").get_data(as_text=True)
    assert "신규 경보" in page and "테스트전자" in page and "새 알림" in page and "마지막 점검" in page
    assert 'id="alert-count" hidden' in page  # 피드를 열면 0
    assert 'id="alert-count" hidden' in c.get("/").get_data(as_text=True)


def test_feed_shows_only_my_companies(app, client_fake):
    watch(app, owner="member:someone")
    run(app)
    client_fake.add_filing("20261201000999", "소송등의제기")
    run(app)
    c = admin(app)
    assert "feed-kind" not in c.get("/monitor").get_data(as_text=True)
    assert "feed-kind" in c.get("/monitor?all=1").get_data(as_text=True)  # 관리자는 전체 보기 가능


def test_run_now_admin_only(app, tmp_path, client_fake):
    watch(app)
    c = admin(app)
    resp = post(c, "/monitor/run")
    assert resp.status_code == 302 and app.extensions["monitor_store"].runs()[0]["status"] == "done"
    anon = app.test_client()
    assert post(anon, "/monitor/run").status_code == 302  # 로그인 화면으로


def test_scheduled_endpoint_needs_token(app):
    c = app.test_client()
    assert c.post("/monitor/scheduled").status_code == 403
    assert c.post("/monitor/scheduled", headers={"Authorization": "Bearer wrong"}).status_code == 403
    resp = c.post("/monitor/scheduled", headers={"Authorization": "Bearer secret-token"})
    assert resp.status_code == 202 and resp.get_json()["status"] == "started"  # 로그인·CSRF 없이


def test_scheduled_endpoint_closed_without_token(tmp_path, client_fake):
    app = make_app(tmp_path, client_fake, MONITOR_SYNC=True, MONITOR_TOKEN="")
    assert app.test_client().post("/monitor/scheduled", headers={"Authorization": "Bearer "}).status_code == 404


def test_scheduled_reports_running(app):
    app.extensions["monitor_store"].start_run("다른 점검")
    resp = app.test_client().post("/monitor/scheduled", headers={"Authorization": "Bearer secret-token"})
    assert resp.status_code == 200 and resp.get_json()["status"] == "running"


def test_cache_delete_prefix(app):
    db = app.extensions["service"].db
    db.cache_set("fs:1:2025", [1])
    db.cache_set("fs:10:2025", [1])
    db.cache_delete_prefix("fs:1:")
    assert db.cache_get("fs:1:2025", 999) is None and db.cache_get("fs:10:2025", 999) == [1]


def test_rule_change_rebaselines_without_alerts(app, client_fake):
    watch(app)
    store = run(app)
    state_now = store.get_state(CORP)
    state_now["rules_version"] = "예전 규칙"
    state_now["grade"] = {"label": "위험", "level": 4}  # 예전 규칙으로는 '위험'이었다고 가정
    store.put_state(CORP, "테스트전자", state_now)
    run(app)
    assert store.events(None) == []  # 규칙이 바뀐 날은 알리지 않음
    assert store.get_state(CORP)["rules_version"] == mon.RULES_VERSION
