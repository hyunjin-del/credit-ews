"""화면이 제대로 뜨는지 확인하는 테스트입니다(데모 모드 + 가짜 DART 모드)."""
from datetime import date


# ---------- 데모 모드 ----------
def test_demo_home_shows_banner(demo_app):
    res = demo_app.test_client().get("/")
    html = res.get_data(as_text=True)
    assert res.status_code == 200
    assert "데모 모드" in html


def test_demo_search_finds_virtual_companies(demo_app):
    html = demo_app.test_client().get("/companies?q=가상").get_data(as_text=True)
    assert "한빛정밀(가상)" in html and "새벽건설(가상)" in html and "푸른식품(가상)" in html


def test_demo_company_page_shows_ratios_and_filings(demo_app):
    res = demo_app.test_client().get("/company/99000002")
    html = res.get_data(as_text=True)
    assert res.status_code == 200
    assert "새벽건설(가상)" in html
    assert "이자보상배율" in html and "부채비율" in html
    assert "전환사채권발행결정" in html
    assert str(date.today().year - 1) in html  # 최근 연도가 표에 있음
    assert html.count("<svg") >= 4  # 차트 4개


def test_demo_company_page_shows_grade_and_alerts(demo_app):
    html = demo_app.test_client().get("/company/99000002").get_data(as_text=True)
    assert "위험 등급" in html and "grade-4" in html
    assert "조기경보 점검 결과" in html
    assert "계속기업" in html  # R6 경보 내용
    healthy = demo_app.test_client().get("/company/99000001").get_data(as_text=True)
    assert "grade-1" in healthy and "울린 경보가 없습니다" in healthy


def test_demo_stressed_company_numbers(demo_app):
    service = demo_app.extensions["service"]
    analysis = service.financial_analysis("99000002")
    assert len(analysis) == 3
    latest = analysis[-1]["ratios"]
    assert latest["interest_coverage"] < 0          # 영업손실
    assert latest["debt_ratio"] > 400               # 5150 / 750
    assert latest["operating_cash_flow"] < 0
    assert latest["revenue_growth"] < 0


def test_unknown_company_returns_404(demo_app):
    assert demo_app.test_client().get("/company/12345678").status_code == 404


def test_invalid_code_returns_400(demo_app):
    assert demo_app.test_client().get("/company/abc").status_code == 400


# ---------- 가짜 DART를 쓰는 실제 모드 ----------
def test_live_search_downloads_corp_codes_once(live_app, fake_client):
    client = live_app.test_client()
    assert "테스트전자" in client.get("/companies?q=테스트").get_data(as_text=True)
    client.get("/companies?q=005930")
    assert fake_client.calls.count("corp_codes") == 1  # 두 번째 검색은 DB에 저장된 목록 사용


def test_switching_from_demo_to_live_replaces_demo_company_list(tmp_path, fake_client):
    """데모 모드로 먼저 쓴 DB를 실제 모드에서 그대로 써도, 실제 회사 목록을 새로 받아 와야 합니다."""
    from app import create_app
    db_path = str(tmp_path / "shared.sqlite3")
    demo = create_app({"DEMO_MODE": True, "DART_API_KEY": "", "DATABASE_PATH": db_path})
    assert "새벽건설(가상)" in demo.test_client().get("/companies?q=가상").get_data(as_text=True)

    live = create_app({"DEMO_MODE": False, "DART_API_KEY": "k", "DATABASE_PATH": db_path, "DART_CLIENT": fake_client})
    html = live.test_client().get("/companies?q=테스트").get_data(as_text=True)
    assert "테스트전자" in html
    assert fake_client.calls.count("corp_codes") == 1


def test_live_company_page_uses_cfs_then_ofs_and_caches(live_app, fake_client):
    client = live_app.test_client()
    res = client.get("/company/00126380")
    html = res.get_data(as_text=True)
    assert res.status_code == 200
    assert "테스트전자" in html
    assert "dart.fss.or.kr/dsaf001/main.do?rcpNo=20261101000123" in html  # 공시 원문 링크

    fs_calls_first = [c for c in fake_client.calls if isinstance(c, tuple) and c[0] == "fs"]
    assert ("fs", 2025, "CFS") in fs_calls_first
    assert ("fs", 2024, "OFS") in fs_calls_first  # 연결이 없으면 별도로 대체

    client.get("/company/00126380")  # 두 번째 방문
    fs_calls_after = [c for c in fake_client.calls if isinstance(c, tuple) and c[0] == "fs"]
    assert len(fs_calls_after) == len(fs_calls_first)  # 캐시 덕분에 DART를 다시 부르지 않음


def test_live_analysis_years(live_app):
    service = live_app.extensions["service"]
    analysis = service.financial_analysis("00126380", today=date(2026, 12, 8))
    assert [a["year"] for a in analysis] == [2023, 2024, 2025]
    assert analysis[-1]["fs_div"] == "CFS"
    assert analysis[-1]["ratios"]["debt_ratio"] == 50.0  # 500 / 1000
    assert round(analysis[-1]["ratios"]["revenue_growth"], 1) == 20.0  # 1200 vs 1000


# ---------- 감사의견을 못 찾을 때와 공시 목록 접기 ----------
from app.dart_client import NoDataError  # noqa: E402
from tests.conftest import FakeDartClient  # noqa: E402


class AuditOnlyLastYearClient(FakeDartClient):
    """최근 연도(2025)에는 감사의견이 없고 전년도(2024)에만 있는 경우."""

    def get_audit_opinion(self, corp_code, year, report="annual"):
        self.calls.append(("audit", year))
        if year == 2025:
            raise NoDataError("013")
        return [{"bsns_year": "제56기(당기)", "adtor": "테스트회계법인", "adt_opinion": "적정"}]


class NoAuditClient(FakeDartClient):
    def get_audit_opinion(self, corp_code, year, report="annual"):
        self.calls.append(("audit", year))
        raise NoDataError("013")


class ManyFilingsClient(FakeDartClient):
    def list_filings(self, corp_code, begin, end):
        rows = [{"rcept_dt": f"202611{d:02d}", "report_nm": f"기타공시{d}", "flr_nm": "테스트", "rcept_no": f"202611{d:02d}000001"}
                for d in range(1, 15)]
        rows.append({"rcept_dt": "20260105", "report_nm": "최대주주변경", "flr_nm": "테스트", "rcept_no": "20260105000009"})
        return rows


def _live(tmp_path, client):
    from app import create_app
    return create_app({"DEMO_MODE": False, "DART_API_KEY": "k", "DATABASE_PATH": str(tmp_path / "t.sqlite3"),
                       "DART_CLIENT": client})


def test_audit_falls_back_to_previous_year(tmp_path):
    client = AuditOnlyLastYearClient()
    data = _live(tmp_path, client).extensions["service"].company_overview("00126380", today=date(2026, 12, 8))
    r6 = next(r for r in data["rules"] if r.rule_id == "R6")
    assert r6.status == "정상" and "적정" in r6.detail
    assert ("audit", 2025) in client.calls and ("audit", 2024) in client.calls


def test_audit_missing_shows_reason_and_is_not_cached(tmp_path):
    client = NoAuditClient()
    app = _live(tmp_path, client)
    service = app.extensions["service"]
    data = service.company_overview("00126380", today=date(2026, 12, 8))
    r6 = next(r for r in data["rules"] if r.rule_id == "R6")
    assert r6.status == "확인 불가" and "013" in r6.detail and "2025" in r6.detail
    before = client.calls.count(("audit", 2025))
    service.company_overview("00126380", today=date(2026, 12, 8))
    assert client.calls.count(("audit", 2025)) == before + 1  # '없음'을 저장하지 않아 다시 물어봄


def test_long_filing_list_is_collapsed_and_flagged(tmp_path):
    html = _live(tmp_path, ManyFilingsClient()).test_client().get("/company/00126380").get_data(as_text=True)
    assert "나머지 5건 더 보기" in html
    assert "경보 관련" in html
    assert 'href="#rules"' in html and 'id="rules"' in html
    assert html.index('id="rules"') < html.index('id="finance"') < html.index('id="filings"')  # 점검 결과가 위쪽


# ---------- 배포 관련 ----------
def test_repo_link_in_footer_only_when_configured(tmp_path):
    from app import create_app
    with_link = create_app({"DEMO_MODE": True, "DART_API_KEY": "", "DATABASE_PATH": str(tmp_path / "a.sqlite3"),
                            "SITE_REPO_URL": "https://github.com/example/credit-ews"})
    assert "https://github.com/example/credit-ews" in with_link.test_client().get("/").get_data(as_text=True)
    without = create_app({"DEMO_MODE": True, "DART_API_KEY": "", "DATABASE_PATH": str(tmp_path / "b.sqlite3"),
                          "SITE_REPO_URL": ""})
    assert "GitHub에서 코드 보기" not in without.test_client().get("/").get_data(as_text=True)


def test_demo_home_links_to_three_example_companies(demo_app):
    html = demo_app.test_client().get("/companies").get_data(as_text=True)
    for code in ("99000001", "99000002", "99000003"):
        assert f"/company/{code}" in html


def test_site_name_and_home_is_fi_landing(demo_app):
    client = demo_app.test_client()
    html = client.get("/").get_data(as_text=True)
    assert "금융 건전성 조기경보" in html and "기업 여신 조기경보" not in html
    assert "내 돈을 맡긴 저축은행·신협·농협·새마을금고" in html  # 첫 화면 = 서민금융기관 건전성
    res = client.get("/?q=가상")  # 예전 검색 주소는 기업 검색으로
    assert res.status_code == 302 and "/companies?q=" in res.headers["Location"]
