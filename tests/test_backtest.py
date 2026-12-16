"""백테스트(과거 검증) 테스트."""
import json
from datetime import date

import pytest

from app import backtest as bt
from app import create_app
from app.dart_client import DartError, NoDataError
from tests.conftest import NO_LOGIN, make_rows

GOOD = make_rows(1_000 * 10**8, 100 * 10**8, 400 * 10**8, 1_000 * 10**8)
BAD = make_rows(100 * 10**8, -80 * 10**8, 900 * 10**8, -50 * 10**8)

CORPS = [  # (고유번호, 이름, 종목코드, 재무제표)
    ("00000011", "부실가", "000011", BAD),
    ("00000012", "건강가", "000012", GOOD),
    ("00000013", "이미부실", "000013", BAD),
    ("00000014", "상폐가", "000014", BAD),      # 지금은 상장폐지(목록에 E로 나옴)지만 종목코드가 남아 있음
    ("00000015", "비상장가", None, BAD),
    ("00000016", "재무없음", "000016", None),
    ("00000017", "가나기업인수목적1호", "000017", GOOD),  # 스팩: 해산은 정상 절차 → 제외
    ("00000018", "다라증권", "000018", GOOD),            # 금융회사(업종 66) → 제외
    ("00000019", "마바스팩", "000019", GOOD),            # 스팩 이름 → 비교 회사 모집단에서도 제외
]
EVENTS = [  # (고유번호, 지금 법인구분, 공시일, 보고서명)
    ("00000011", "K", "20230915", "주요사항보고서(부도발생)"),
    ("00000014", "E", "20231010", "주요사항보고서(회생절차개시신청)"),
    ("00000015", "E", "20231201", "주요사항보고서(파산신청)"),
    ("00000013", "K", "20230301", "주요사항보고서(회생절차개시신청)"),
    ("00000013", "K", "20230801", "주요사항보고서(회생절차개시신청)"),
    ("00000012", "K", "20230801", "주요사항보고서(유상증자결정)"),
    ("00000017", "K", "20231101", "주요사항보고서(해산사유발생)"),
]


class BacktestClient:
    def __init__(self):
        self.scans = []

    def download_corp_codes(self):
        return [{"corp_code": c, "corp_name": n, "stock_code": s, "modify_date": "20260101"} for c, n, s, _ in CORPS]

    def list_all_filings_page(self, begin, end, pblntf_ty, page):
        self.scans.append((begin, end, page))
        rows = [{"corp_code": c, "corp_name": dict((x[0], x[1]) for x in CORPS)[c], "corp_cls": cls, "rcept_dt": d,
                 "report_nm": nm, "rcept_no": d + c[-3:]} for c, cls, d, nm in EVENTS if begin <= d <= end]
        return {"list": rows, "total_page": 1}

    def get_company(self, corp_code):
        name = dict((c, n) for c, n, _, _ in CORPS)[corp_code]
        return {"corp_code": corp_code, "corp_name": name, "corp_cls": "Y", "acc_mt": "12",
                "induty_code": "661" if corp_code == "00000018" else "264"}

    def list_filings(self, corp_code, begin, end):
        titles = []
        for y in range(2019, 2026):
            titles += [f"사업보고서 ({y}.12)", f"분기보고서 ({y}.03)", f"반기보고서 ({y}.06)", f"분기보고서 ({y}.09)"]
        return [{"rcept_dt": begin, "report_nm": t, "flr_nm": "", "rcept_no": f"{begin}{i:06d}"}
                for i, t in enumerate(titles)]

    def get_financial_statements(self, corp_code, year, report="annual", fs_div="CFS"):
        rows = dict((c, f) for c, _, _, f in CORPS)[corp_code]
        if rows is None or fs_div != "CFS" or year > 2022:
            raise NoDataError("013")
        return rows

    def get_audit_opinion(self, corp_code, year, report="annual"):
        return [{"bsns_year": "당기", "adtor": "테스트회계법인", "adt_opinion": "적정", "emphs_matter": "-"}]


@pytest.fixture
def bt_app(tmp_path):
    app = create_app({"DEMO_MODE": False, "DART_API_KEY": "k", "DATABASE_PATH": str(tmp_path / "bt.sqlite3"),
                      "DART_CLIENT": BacktestClient(), "BACKTEST_FILE": str(tmp_path / "bt" / "result.json"),
                      **NO_LOGIN})
    app.config["TESTING"] = True
    return app


def run_small(app, **kw):
    options = bt.Options(cohorts=[2023], controls=kw.pop("controls", 5), pause=0)
    return bt.run(app.extensions["service"], options, today=date(2026, 12, 9), log=lambda m: None, **kw)


# ---------------------------------------------------------------- 작은 함수
def test_outcome_keywords():
    assert bt.is_outcome("주요사항보고서(부도발생)")
    assert bt.is_outcome("주요사항보고서 (회생절차 개시신청)")
    assert bt.is_outcome("[기재정정]주요사항보고서(채권은행등의관리절차개시)")
    assert not bt.is_outcome("주요사항보고서(유상증자결정)")
    assert not bt.is_outcome("회생절차종결결정")


def test_windows_cover_whole_range_without_gaps():
    parts = list(bt.windows(date(2022, 1, 1), date(2022, 12, 31)))
    assert parts[0][0] == date(2022, 1, 1) and parts[-1][1] == date(2022, 12, 31)
    for (a, b), (c, _) in zip(parts, parts[1:]):
        assert (c - b).days == 1 and (b - a).days <= 89


def test_auc():
    assert bt.auc([5, 6], [1, 2]) == 1.0
    assert bt.auc([1], [1]) == 0.5
    assert bt.auc([], [1]) is None


def test_summarize_weights_controls_back_to_population():
    rows = ([{"group": "event", "cohort": "c", "level": 4, "score": 8}] * 2
            + [{"group": "event", "cohort": "c", "level": 1, "score": 0}]
            + [{"group": "control", "cohort": "c", "level": 1, "score": 0}] * 9
            + [{"group": "control", "cohort": "c", "level": 4, "score": 7}])
    s = bt.summarize(rows, [{"date": "c", "pool": 100, "controls_used": 10, "controls_tried": 10}])
    grades = {g["grade"]: g for g in s["by_grade"]}
    # 비교 회사 1곳 = 모집단 10곳. 위험: 부실 2 / (2 + 10) → 16.67%
    assert grades["위험"]["default_rate"] == 16.67
    assert grades["정상"]["default_rate"] == round(100 / 91, 2)
    assert grades["관심"]["default_rate"] is None
    assert s["hit_rate_caution"] == 66.7 and s["false_alarm_caution"] == 10.0
    assert s["base_rate"] == round(300 / 103, 2)


def test_throttled_client_counts_and_pauses():
    slept = []

    class C:
        def ping(self):
            return "pong"
    t = bt.ThrottledClient(C(), 0.1, sleep=slept.append)
    assert t.ping() == "pong" and t.calls == 1 and slept == [0.1]


# ---------------------------------------------------------------- 전체 실행
def test_run_grades_events_as_of_snapshot(bt_app):
    result = run_small(bt_app)
    rows = {r["corp_name"]: r for r in result["rows"]}
    # 부실 회사: 1년 안 부실 공시 + 당시 상장. 이미 부실·비상장은 빠짐
    events = {r["corp_name"] for r in result["rows"] if r["group"] == "event"}
    assert events == {"부실가", "상폐가"}
    assert result["excluded"]["already_distressed"] == 1
    assert result["excluded"]["unlisted"] == 1
    # 비교 회사: 앞뒤 1년 부실 공시가 없는 상장사만, 재무제표 없으면 빠짐
    assert {r["corp_name"] for r in result["rows"] if r["group"] == "control"} == {"건강가"}
    assert result["excluded"]["no_financials_control"] == 1
    assert result["excluded"]["special_purpose"] == 1 and result["excluded"]["financial"] == 1
    assert result["cohorts"][0]["controls_tried"] == 3  # 건강가·재무없음·다라증권(스팩은 모집단에서 빠짐)
    assert result["cohorts"][0]["pool"] == 3
    # 기준일 2023-06-30 → 2022년 사업보고서까지 사용
    assert rows["부실가"]["fs_year"] == 2022
    assert rows["부실가"]["level"] > rows["건강가"]["level"]
    assert rows["상폐가"]["event_title"].endswith("(회생절차개시신청)")
    assert result["summary"]["auc"] == 1.0  # 부실 회사 점수가 비교 회사보다 모두 높음
    # 부실 공시 검색은 기준일 전후 1년 전체를 3개월씩 나눠 조회
    scans = bt_app.config["DART_CLIENT"].scans
    assert scans[0][0] == "20220630" and scans[-1][1] == "20240630"


def test_run_reuses_saved_data_on_second_run(bt_app):
    first = run_small(bt_app)
    second = run_small(bt_app)
    assert first["dart_calls"] > 0 and second["dart_calls"] == 0
    assert first["summary"] == second["summary"]


def test_run_refuses_cohort_without_full_year(bt_app):
    with pytest.raises(ValueError):
        bt.run(bt_app.extensions["service"], bt.Options([2026], 5, pause=0), today=date(2026, 12, 9),
               log=lambda m: None)


def test_daily_limit_stops_run(bt_app):
    def limited(*a, **k):
        raise DartError("020")
    bt_app.config["DART_CLIENT"].get_financial_statements = limited
    with pytest.raises(DartError):
        run_small(bt_app)


def test_save_and_load(bt_app, tmp_path):
    result = run_small(bt_app)
    json_path, csv_path = bt.save(result, tmp_path / "out")
    assert bt.load_result(json_path)["summary"] == result["summary"]
    text = csv_path.read_text(encoding="utf-8-sig")
    assert text.splitlines()[0].startswith("기준일,구분,회사명") and "부실가" in text


# ---------------------------------------------------------------- 화면
def test_demo_page_shows_example_label(demo_app):
    html = demo_app.test_client().get("/backtest").get_data(as_text=True)
    assert "예시 화면" in html and "가상 숫자" in html and "적중률" in html and "등급별 1년 내 부실 발생률" in html


def test_live_page_without_result(bt_app):
    html = bt_app.test_client().get("/backtest").get_data(as_text=True)
    assert "아직 백테스트 결과가 없습니다" in html and "python -m app.backtest" in html
    assert bt_app.test_client().get("/backtest/companies.csv").status_code == 404


def test_live_page_with_result(bt_app):
    result = run_small(bt_app)
    bt.save(result, bt.Path(bt_app.config["BACKTEST_FILE"]).parent)
    client = bt_app.test_client()
    html = client.get("/backtest").get_data(as_text=True)
    assert "부실가" in html and "예시 화면" not in html and "dart.fss.or.kr" in html
    resp = client.get("/backtest/companies.csv")
    assert resp.status_code == 200 and "상폐가" in resp.get_data().decode("utf-8-sig")


def test_company_page_shows_grade_rate_line(demo_app):
    client = demo_app.test_client()
    corp = next(iter(__import__("app.demo_data", fromlist=["COMPANIES"]).COMPANIES))
    html = client.get(f"/company/{corp}").get_data(as_text=True)
    assert "과거 검증:" in html and "예시 숫자" in html


def test_grade_note_only_for_real_results(bt_app):
    assert bt.grade_note(bt.example_result(), "위험") is None
    result = run_small(bt_app)
    note = bt.grade_note(result, "관심")
    assert note and "'관심' 등급 회사의 1년 내 부실 공시 발생률" in note
    assert bt.grade_note(result, "위험") is None  # 그 등급 회사가 없으면 줄을 넣지 않음


def test_report_evidence_includes_backtest_line(bt_app):
    result = run_small(bt_app)
    bt.save(result, bt.Path(bt_app.config["BACKTEST_FILE"]).parent)
    from app.report_routes import base_blocks
    service = bt_app.extensions["service"]
    with bt_app.test_request_context():
        overview = service.company_overview("00000012", date(2023, 6, 30))
        blocks = base_blocks(overview, {"status": "unavailable", "reason": "-"}, {"status": "unavailable"})
    grade_block = next(b for b in blocks if b.id == "G-위험등급")
    assert any(line.startswith("백테스트(") for line in grade_block.lines)


def test_example_result_is_consistent():
    r = bt.example_result()
    assert r["example"] and r["summary"]["events"] == 60
    rates = [g["default_rate"] for g in r["summary"]["by_grade"]]
    assert rates == sorted(rates)  # 예시에서도 등급이 나쁠수록 부실률이 높게
    json.dumps(r, ensure_ascii=False)


def test_throttled_client_retries_network_errors():
    slept, tries = [], []

    class Flaky:
        def ping(self):
            tries.append(1)
            if len(tries) < 3:
                raise DartError("network", "연결 실패")
            return "pong"
    t = bt.ThrottledClient(Flaky(), 0, sleep=slept.append)
    assert t.ping() == "pong" and len(tries) == 3 and slept == [10, 30]

    class Down:
        def ping(self):
            raise DartError("network", "연결 실패")
    with pytest.raises(DartError):
        bt.ThrottledClient(Down(), 0, sleep=lambda s: None).ping()


def test_network_error_message_hides_api_key():
    import requests
    from app.dart_client import DartClient

    class Boom:
        def get(self, url, params=None, timeout=None):
            raise requests.ConnectTimeout(f"{url}?crtfc_key={params['crtfc_key']} timed out")
    client = DartClient("SECRET-KEY-123", session=Boom())
    with pytest.raises(DartError) as info:
        client.get_company("00126380")
    assert "SECRET-KEY-123" not in str(info.value) and "시간 초과" in str(info.value)


def test_home_page_shows_backtest_proof_only_for_real_result(bt_app, demo_app):
    assert "과거 검증: 1년 안에" not in demo_app.test_client().get("/companies").get_data(as_text=True)  # 예시 숫자는 안 씀
    assert "공시 속 위험 신호를 읽어보세요" in bt_app.test_client().get("/companies").get_data(as_text=True)
    result = run_small(bt_app)
    bt.save(result, bt.Path(bt_app.config["BACKTEST_FILE"]).parent)
    page = bt_app.test_client().get("/companies").get_data(as_text=True)
    danger = bt.grade_rate(result, "위험")["events"]
    assert f"상장사 {result['summary']['events']}곳 중\n    {danger}곳을 미리" in page
