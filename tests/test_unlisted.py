"""비상장사 감사보고서 재무 추출(F7) 테스트. 실제 DART·Claude는 부르지 않습니다."""
import io
import zipfile

import pytest

from app import unlisted as ul
from app.dart_client import NoDataError
from app.early_warning import WARN
from tests.conftest import FakeDartClient
from tests.test_risk_report import make_app, post, signed_in

UNLISTED = "00000002"  # 가짜 DART의 '테스트전자서비스'(비상장)
R2024, R2023 = "20250320000111", "20240322000222"

DOC_2024 = """<?xml version="1.0" encoding="utf-8"?>
<DOCUMENT><BODY>
<TITLE>독립된 감사인의 감사보고서</TITLE>
<P>감사의견: 우리는 주식회사 테스트전자서비스의 재무제표가 중요성의 관점에서 공정하게 표시하고 있다고 의견을 표명합니다.</P>
<P>계속기업 관련 중요한 불확실성: 회사는 당기 중 영업손실 1,500,000천원이 발생하였으며 유동부채가 유동자산을 초과하고 있습니다.</P>
<TITLE>재 무 상 태 표</TITLE>
<P>(단위 : 천원)</P>
<TABLE><TR><TH>과목</TH><TH>당기</TH><TH>전기</TH></TR>
<TR><TD>유동자산</TD><TD>3,000,000</TD><TD>3,500,000</TD></TR>
<TR><TD>자산총계</TD><TD>10,000,000</TD><TD>11,000,000</TD></TR>
<TR><TD>유동부채</TD><TD>4,000,000</TD><TD>3,000,000</TD></TR>
<TR><TD>단기차입금</TD><TD>2,500,000</TD><TD>2,000,000</TD></TR>
<TR><TD>장기차입금</TD><TD>1,000,000</TD><TD>1,200,000</TD></TR>
<TR><TD>부채총계</TD><TD>7,000,000</TD><TD>6,500,000</TD></TR>
<TR><TD>자본금</TD><TD>2,000,000</TD><TD>2,000,000</TD></TR>
<TR><TD>이익잉여금(결손금)</TD><TD>(1,000,000)</TD><TD>500,000</TD></TR>
<TR><TD>자본총계</TD><TD>3,000,000</TD><TD>4,500,000</TD></TR></TABLE>
<TITLE>손 익 계 산 서</TITLE>
<TABLE><TR><TD>매출액</TD><TD>20,000,000</TD><TD>24,000,000</TD></TR>
<TR><TD>영업이익(손실)</TD><TD>(1,500,000)</TD><TD>300,000</TD></TR>
<TR><TD>이자비용</TD><TD>250,000</TD><TD>200,000</TD></TR>
<TR><TD>당기순이익(손실)</TD><TD>(1,500,000)</TD><TD>100,000</TD></TR></TABLE>
<TITLE>현 금 흐 름 표</TITLE>
<TABLE><TR><TD>영업활동현금흐름</TD><TD>(800,000)</TD><TD>400,000</TD></TR></TABLE>
<TITLE>주석</TITLE>
<P>1. 일반사항 ... 금액 77,777,777 은 주석에만 있음</P>
</BODY></DOCUMENT>"""

DOC_2023 = DOC_2024.replace("계속기업 관련 중요한 불확실성", "기타사항").replace("<TD>3,000,000</TD><TD>3,500,000</TD>", "<TD>3,500,000</TD><TD>3,800,000</TD>")


def zip_of(xml: str, name: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{name}.xml", xml.encode("utf-8"))
    return buf.getvalue()


def extraction(current: dict, previous: dict, going=True, unit="천원") -> dict:
    keys = list(ul.ITEMS)
    return {
        "unit": unit, "statement_type": "별도",
        "periods": [
            {"label": "당기", "items": {k: current.get(k) for k in keys},
             "borrowings": [{"name": "단기차입금", "amount": "2,500,000"}, {"name": "장기차입금", "amount": "1,000,000"}]},
            {"label": "전기", "items": {k: previous.get(k) for k in keys},
             "borrowings": [{"name": "단기차입금", "amount": "2,000,000"}]},
        ],
        "audit": {"opinion": "적정",
                  "going_concern_quote": "회사는 당기 중 영업손실 1,500,000천원이 발생하였으며 유동부채가 유동자산을 초과하고 있습니다." if going else None,
                  "emphasis_quote": None},
    }


CUR = {"revenue": "20,000,000", "operating_income": "(1,500,000)", "net_income": "(1,500,000)",
       "interest_expense": "250,000", "total_assets": "10,000,000", "total_liabilities": "7,000,000",
       "total_equity": "3,000,000", "current_assets": "3,000,000", "current_liabilities": "4,000,000",
       "issued_capital": "2,000,000", "retained_earnings": "(1,000,000)", "operating_cash_flow": "(800,000)"}
PREV = {"revenue": "24,000,000", "operating_income": "300,000", "net_income": "100,000", "interest_expense": "200,000",
        "total_assets": "11,000,000", "total_liabilities": "6,500,000", "total_equity": "4,500,000",
        "current_assets": "3,500,000", "current_liabilities": "3,000,000", "issued_capital": "2,000,000",
        "retained_earnings": "500,000", "operating_cash_flow": "400,000"}


class UnlistedDart(FakeDartClient):
    def get_company(self, corp_code):
        if corp_code == UNLISTED:
            return {"corp_code": UNLISTED, "corp_name": "테스트전자서비스", "corp_cls": "E", "stock_code": "",
                    "ceo_nm": "김비상", "acc_mt": "12", "bizr_no": "", "est_dt": "20050101", "induty_code": "264"}
        return super().get_company(corp_code)

    def list_filings(self, corp_code, begin, end, max_pages=5, pblntf_ty=None):
        if corp_code == UNLISTED and pblntf_ty == "F":
            return [
                {"rcept_dt": "20250320", "report_nm": "감사보고서 (2024.12)", "flr_nm": "한빛회계법인", "rcept_no": R2024},
                {"rcept_dt": "20250320", "report_nm": "연결감사보고서 (2024.12)", "flr_nm": "한빛회계법인", "rcept_no": "x"},
                {"rcept_dt": "20240322", "report_nm": "감사보고서 (2023.12)", "flr_nm": "다솜회계법인", "rcept_no": R2023},
            ]
        if corp_code == UNLISTED:
            return []
        return super().list_filings(corp_code, begin, end)

    def get_financial_statements(self, corp_code, year, report="annual", fs_div="CFS"):
        if corp_code == UNLISTED:
            raise NoDataError("013")
        return super().get_financial_statements(corp_code, year, report, fs_div)

    def get_document(self, rcept_no):
        return zip_of(DOC_2024 if rcept_no == R2024 else DOC_2023, rcept_no)


class ExtractClaude:
    def __init__(self, bad_identity=False, fabricate=False):
        self.calls, self.bad_identity, self.fabricate = [], bad_identity, fabricate

    def create_json(self, **kwargs):
        self.calls.append(kwargs)
        assert kwargs["schema"] is ul.EXTRACT_SCHEMA and kwargs["model"] == ul.MODEL
        cur = dict(CUR)
        if "(2023.12)" in kwargs["user"]:
            cur["current_assets"] = "3,500,000"
            data = extraction({**PREV, "current_assets": "3,500,000"}, PREV, going=False)
            data["periods"][1]["items"]["current_assets"] = "3,800,000"
            return data, {"input_tokens": 20_000, "output_tokens": 2_000}
        if self.bad_identity:
            cur["total_equity"] = "2,000,000"  # 원문에는 있는 숫자지만 합계가 안 맞게
        if self.fabricate:
            cur["revenue"] = "21,345,678"     # 원문에 없는 숫자
        return extraction(cur, PREV), {"input_tokens": 20_000, "output_tokens": 2_000}


@pytest.fixture
def dart():
    return UnlistedDart()


@pytest.fixture
def app(tmp_path, dart):
    return make_app(tmp_path, dart, AI_CLIENT=ExtractClaude())


# ---------------------------------------------------------------- 원문 읽기·채점
def test_doc_to_text_and_trim():
    text = ul.doc_to_text(zip_of(DOC_2024, R2024))
    assert "자산총계 | 10,000,000 | 11,000,000" in text
    trimmed = ul.trim_for_statements(text)
    assert "감사의견" in trimmed and "현 금 흐 름 표" in trimmed
    assert "77,777,777" not in trimmed  # 주석은 뺌


@pytest.mark.parametrize("written, value", [
    ("1,234", 1234.0), ("(1,234)", -1234.0), ("△1,234", -1234.0), ("-500", -500.0), ("-", None), (None, None),
])
def test_parse_written(written, value):
    assert ul.parse_written(written) == value


def test_verify_passes_and_converts_unit():
    text = ul.trim_for_statements(ul.doc_to_text(zip_of(DOC_2024, R2024)))
    years, audit, checks = ul.verify(extraction(CUR, PREV), text, 2024)
    cur = next(y for y in years if y["year"] == 2024)
    assert cur["items"]["total_assets"] == 10_000_000_000  # 천원 → 원
    assert cur["items"]["operating_income"] == -1_500_000_000
    assert cur["items"]["borrowings"] == 3_500_000_000
    assert all(i["ok"] for i in checks["identity"])
    assert checks["items_verified"] == checks["items_total"] and not checks["dropped"]
    assert audit["going_concern_quote"] and checks["quotes"][0]["ok"]


def test_verify_drops_number_not_in_source():
    text = ul.trim_for_statements(ul.doc_to_text(zip_of(DOC_2024, R2024)))
    years, _, checks = ul.verify(extraction({**CUR, "revenue": "21,345,678"}, PREV), text, 2024)
    assert next(y for y in years if y["year"] == 2024)["items"]["revenue"] is None
    assert any("21,345,678" in d for d in checks["dropped"])


def test_verify_drops_balance_sheet_when_identity_fails():
    text = ul.trim_for_statements(ul.doc_to_text(zip_of(DOC_2024, R2024)))
    years, _, checks = ul.verify(extraction({**CUR, "total_equity": "2,000,000"}, PREV), text, 2024)
    cur = next(y for y in years if y["year"] == 2024)
    assert cur["items"]["total_assets"] is None and cur["items"]["revenue"] == 20_000_000_000
    assert not checks["identity"][0]["ok"] and any("재무상태표 합계" in n for n in cur["notes"])


def test_verify_rejects_unknown_unit_and_fake_quote():
    text = ul.trim_for_statements(ul.doc_to_text(zip_of(DOC_2024, R2024)))
    years, _, checks = ul.verify(extraction(CUR, PREV, unit="확인불가"), text, 2024)
    assert years == [] and checks["fatal"]
    data = extraction(CUR, PREV)
    data["audit"]["going_concern_quote"] = "원문에 없는 문장입니다."
    _, audit, checks = ul.verify(data, text, 2024)
    assert audit["going_concern_quote"] is None and not checks["quotes"][0]["ok"]


def test_audit_report_filings_skips_consolidated(app):
    filings = app.extensions["service"].audit_report_filings(UNLISTED)
    assert [f["fiscal_year"] for f in filings] == [2024, 2023]
    assert filings[0]["auditor"] == "한빛회계법인" and "연결" not in filings[0]["title"]


# ---------------------------------------------------------------- 화면 흐름
def test_unlisted_page_offers_extraction_to_admin(app):
    admin = signed_in(app)
    page = admin.get(f"/company/{UNLISTED}").get_data(as_text=True)
    assert "외부감사 대상" in page and "감사보고서에서 재무제표 추출" in page and "감사보고서 (2024.12)" in page


def test_extract_then_company_page_uses_extracted_financials(app):
    admin = signed_in(app)
    resp = post(admin, f"/company/{UNLISTED}/extract")
    assert resp.status_code == 302 and resp.headers["Location"].endswith("#finance")
    store = app.extensions["extraction_store"]
    done = store.done_for(UNLISTED)
    assert len(done) == 2 and all(r["cost_usd"] > 0 for r in done)

    overview = app.extensions["service"].company_overview(UNLISTED)
    assert overview["fs_source"] == "audit_report"
    assert [a["year"] for a in overview["analysis"]] == [2022, 2023, 2024]
    assert overview["analysis"][-1]["fs_div"] == "AUDIT"
    r6 = next(r for r in overview["rules"] if r.rule_id == "R6")
    assert r6.status == WARN and "계속기업" in r6.detail and "감사인 교체" in r6.detail
    assert r6.evidence[0]["url"].endswith(R2024)

    page = admin.get(f"/company/{UNLISTED}").get_data(as_text=True)
    assert "감사보고서에서 추출한 재무" in page and "추출·채점 내역 보기" in page
    detail = admin.get(f"/company/{UNLISTED}/extraction").get_data(as_text=True)
    assert "자산총계 = 부채총계 + 자본총계 → 맞음" in detail and "원문과 같음" in detail

    resp = post(admin, f"/company/{UNLISTED}/extract")  # 두 번째는 할 일 없음(비용 0)
    assert len(app.extensions["claude"].calls) == 2


def test_extraction_with_failed_identity_still_saves_income_statement(tmp_path, dart):
    app = make_app(tmp_path, dart, AI_CLIENT=ExtractClaude(bad_identity=True))
    post(signed_in(app), f"/company/{UNLISTED}/extract")
    last = app.extensions["service"].company_overview(UNLISTED)["analysis"][-1]
    assert last["year"] == 2024 and last["items"]["total_assets"] is None and last["items"]["revenue"] == 20_000_000_000


def test_extract_needs_admin_budget_and_ai(tmp_path, dart):
    app = make_app(tmp_path, dart, AI_CLIENT=ExtractClaude())
    anon = app.test_client()
    assert post(anon, f"/company/{UNLISTED}/extract").status_code == 302  # 로그인 화면으로
    poor = make_app(tmp_path / "p", dart, AI_CLIENT=ExtractClaude(), AI_MONTHLY_BUDGET_USD=0.05)
    admin = signed_in(poor)
    post(admin, f"/company/{UNLISTED}/extract")
    assert poor.extensions["extraction_store"].for_corp(UNLISTED) == []
    assert "AI 예산" in admin.get(f"/company/{UNLISTED}").get_data(as_text=True)
    no_ai = make_app(tmp_path / "n", dart)
    admin = signed_in(no_ai)
    assert "API 키(ANTHROPIC_API_KEY)가 있어야" in admin.get(f"/company/{UNLISTED}").get_data(as_text=True)


def test_dart_document_failure_is_recorded(tmp_path, dart):
    def broken(rcept_no):
        raise NoDataError("013")
    dart.get_document = broken
    app = make_app(tmp_path, dart, AI_CLIENT=ExtractClaude())
    post(signed_in(app), f"/company/{UNLISTED}/extract")
    records = app.extensions["extraction_store"].for_corp(UNLISTED)
    assert all(r["status"] == "failed" and "DART 원문" in r["error"] for r in records)
    assert "지난 추출 실패" in signed_in(app).get(f"/company/{UNLISTED}").get_data(as_text=True)


def test_listed_company_page_has_no_unlisted_panel(app):
    page = signed_in(app).get("/company/00126380").get_data(as_text=True)
    assert "감사보고서에서 재무제표 추출" not in page


def test_extraction_cost_counts_toward_monthly_budget(app):
    post(signed_in(app), f"/company/{UNLISTED}/extract")
    assert ul.ai_month_cost(app, ul.now_text()[:7]) > 0


# ---------------------------------------------------------------- 무차입 회사(2026-12-15 아성다이소 시험)
def debt_free_extraction():
    cur = {**CUR, "interest_expense": None}
    prev = {**PREV, "interest_expense": None}
    data = extraction(cur, prev)
    for p in data["periods"]:
        p["borrowings"] = []
    return data


def test_debt_free_company_gets_zero_borrowings_and_no_interest():
    from app.early_warning import OK, rule_interest_coverage
    from app.financials import ratio_text
    text = ul.trim_for_statements(ul.doc_to_text(zip_of(DOC_2024, R2024)))
    years, _, checks = ul.verify(debt_free_extraction(), text, 2024)
    cur = next(y for y in years if y["year"] == 2024)
    assert cur["items"]["borrowings"] == 0 and cur["items"]["interest_expense"] == 0
    assert ul.NO_BORROWING_NOTE in cur["notes"] and not any(n.startswith("차입금 계정을 찾지 못함") for n in cur["notes"])
    analysis = ul.analysis_from_records([{"fiscal_year": 2024, "data": {"years": years}, "checks": checks}])
    last = analysis[-1]
    assert last["ratios"]["borrowing_dependency"] == 0
    assert ratio_text(last, "interest_coverage", "배") == "이자비용 없음"
    r = rule_interest_coverage(analysis)
    assert r.status == OK and "이자비용 없음" in r.detail


def test_dropped_borrowing_line_stays_unknown():
    text = ul.trim_for_statements(ul.doc_to_text(zip_of(DOC_2024, R2024)))
    data = debt_free_extraction()
    data["periods"][0]["borrowings"] = [{"name": "단기차입금", "amount": "9,876,543"}]  # 원문에 없는 숫자
    years, _, checks = ul.verify(data, text, 2024)
    cur = next(y for y in years if y["year"] == 2024)
    assert cur["items"]["borrowings"] is None and cur["items"]["interest_expense"] is None


def test_old_saved_records_are_reinterpreted():
    """이미 저장된 추출 결과(차입금 None)도 다시 추출하지 않고 화면에서 0으로 보입니다."""
    text = ul.trim_for_statements(ul.doc_to_text(zip_of(DOC_2024, R2024)))
    years, _, checks = ul.verify(debt_free_extraction(), text, 2024)
    for y in years:  # 예전 코드가 저장한 모양으로 되돌림
        y["items"]["borrowings"] = None
        y["items"]["interest_expense"] = None
        y["notes"] = ["차입금 계정을 찾지 못함(차입금의존도 계산 불가)"]
    analysis = ul.analysis_from_records([{"fiscal_year": 2024, "data": {"years": years}, "checks": checks}])
    assert all(a["items"]["borrowings"] == 0 and a["items"]["interest_expense"] == 0 for a in analysis)
