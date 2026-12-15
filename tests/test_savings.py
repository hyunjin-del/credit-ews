"""금융회사·저축은행(F8) 테스트. 실제 예금보험공사·DART는 부르지 않습니다."""
from datetime import date

import re
import pytest

from app import create_app
from app import savings as sv
from app.early_warning import CAUTION, OK, UNKNOWN, WARN
from tests.conftest import NO_LOGIN, FakeDartClient

SAVINGS, BANK = "00000003", "00000004"
TODAY = date(2026, 12, 15)


class FinDart(FakeDartClient):
    def download_corp_codes(self):
        return super().download_corp_codes() + [
            {"corp_code": SAVINGS, "corp_name": "오케이저축은행", "stock_code": None, "modify_date": "20260101"},
            {"corp_code": BANK, "corp_name": "테스트은행", "stock_code": None, "modify_date": "20260101"},
        ]

    def get_company(self, corp_code):
        if corp_code == SAVINGS:
            return {"corp_code": SAVINGS, "corp_name": "오케이저축은행", "corp_cls": "E", "stock_code": "",
                    "ceo_nm": "김저축", "acc_mt": "12", "bizr_no": "", "est_dt": "19700101", "induty_code": "64129"}
        if corp_code == BANK:
            return {"corp_code": BANK, "corp_name": "테스트은행", "corp_cls": "E", "stock_code": "",
                    "ceo_nm": "이은행", "acc_mt": "12", "bizr_no": "", "est_dt": "19700101", "induty_code": "64110"}
        return super().get_company(corp_code)

    def get_financial_statements(self, corp_code, year, report="annual", fs_div="CFS"):
        if corp_code in (SAVINGS, BANK):
            raise AssertionError("금융회사는 일반 재무제표를 부르지 않아야 함")
        return super().get_financial_statements(corp_code, year, report, fs_div)


def bank_rows(ym: str, ok: dict) -> list[dict]:
    """전체 저축은행 20곳(금액 단위 백만원). 'OK저축은행'(0100)의 값만 ok로 바꿈."""
    rows = []
    for i in range(20):
        rows.append({"ym": ym, "finIstCd": f"{i:04d}", "finIstNm": f"가나{i}저축은행",
                     "bisTotCptRto": str(12 + i * 0.3), "nplRto": str(5 + i * 0.5), "ovduRt": str(4 + i * 0.4),
                     "roa": "0.5", "roe": "4.0", "lqdtRto": "180", "totAstAmt": str(1_000_000 + i * 50_000),
                     "lnAmt": "800000", "cnprfAmt": "3000"})
    mine = {"ym": ym, "finIstCd": "0100", "finIstNm": "OK저축은행", "bisTotCptRto": "13.5", "nplRto": "6.0",
            "ovduRt": "5.0", "roa": "0.8", "roe": "6.0", "lqdtRto": "150", "totAstAmt": "13000000",
            "lnAmt": "10000000", "cnprfAmt": "50000"}
    mine.update(ok)
    return rows + [mine]


class FakeKdic:
    def __init__(self, data: dict[str, list[dict]], fail: bool = False):
        self.data, self.fail, self.calls = data, fail, []

    def quarter(self, ym):
        self.calls.append(ym)
        if self.fail:
            raise sv.KdicError("예금보험공사 API 오류: SERVICE_KEY_IS_NOT_REGISTERED_ERROR")
        return self.data.get(ym, [])


def fin_app(tmp_path, kdic=None, key="k"):
    app = create_app({"DEMO_MODE": False, "DART_API_KEY": "test-key", "DATABASE_PATH": str(tmp_path / "f.sqlite3"),
                      "DART_CLIENT": FinDart(), "KDIC_CLIENT": kdic, "DATA_GO_KR_KEY": key if kdic else "",
                      "USERS_DB_PATH": str(tmp_path / "users.sqlite3"), "DATABASE_URL": "", **NO_LOGIN})
    app.config["TESTING"] = True
    return app


def overview(app):
    with app.app_context():
        return app.extensions["service"].company_overview(SAVINGS, TODAY)


# ---------------------------------------------------------------- 도움 함수
def test_name_normalization_matches_latin_and_korean():
    assert sv.normalize_name("(주)SBI저축은행") == sv.normalize_name("에스비아이저축은행")
    assert sv.normalize_name("OK저축은행") == sv.normalize_name("오케이저축은행")
    assert sv.normalize_name("웰컴저축은행 ") == sv.normalize_name("웰컴저축은행")


def test_quarters_before():
    assert sv.quarters_before(TODAY, 3) == ["202609", "202606", "202603"]
    assert sv.quarters_before(date(2026, 3, 1), 2) == ["202512", "202509"]
    assert sv.quarters_before(date(2026, 4, 1), 1) == ["202603"]


def test_is_financial():
    assert sv.is_financial({"induty_code": "64129", "corp_name": "x"})
    assert sv.is_financial({"induty_code": "", "corp_name": "어떤저축은행"})
    assert not sv.is_financial({"induty_code": "264", "corp_name": "테스트전자"})


def test_amount_unit_guess_handles_won_and_million():
    rows_m = bank_rows("202609", {})
    v = sv.values_of(rows_m[-1], rows_m)
    assert v["totAstAmt"] == pytest.approx(130_000)  # 13,000,000백만원 = 13조 = 130,000억
    rows_w = [dict(r, totAstAmt=str(float(r["totAstAmt"]) * 1e6)) for r in rows_m]
    assert sv.values_of(rows_w[-1], rows_w)["totAstAmt"] == pytest.approx(130_000)


# ---------------------------------------------------------------- 규칙
def rules_for(values: dict):
    rows = bank_rows("202609", values)
    v = sv.values_of(rows[-1], rows)
    return {r.rule_id: r for r in sv.savings_rules(v, sv.industry_stats(rows), "202609")}


def test_bis_below_floor_is_immediate_danger():
    r = rules_for({"bisTotCptRto": "7.5"})["S1"]  # 자산 1조 이상 → 규제 8%
    assert r.status == WARN and r.immediate_danger
    small = rules_for({"bisTotCptRto": "7.5", "totAstAmt": "500000"})["S1"]  # 5천억 → 규제 7%
    assert small.status == CAUTION and not small.immediate_danger


def test_bis_ok_and_caution():
    assert rules_for({"bisTotCptRto": "13.5"})["S1"].status == OK
    assert rules_for({"bisTotCptRto": "10.4"})["S1"].status == CAUTION


def test_npl_and_delinquency_by_industry_percentile():
    r = rules_for({"nplRto": "30", "ovduRt": "11"})
    assert r["S2"].status == WARN and "업계 중앙값" in r["S2"].detail
    assert r["S3"].status == CAUTION
    assert rules_for({})["S2"].status == OK


def test_profit_and_liquidity():
    assert rules_for({"cnprfAmt": "-2000", "roa": "-0.3"})["S4"].status == CAUTION
    assert rules_for({"cnprfAmt": "-90000", "roa": "-1.5"})["S4"].status == WARN
    assert rules_for({"lqdtRto": "95"})["S5"].status == WARN
    assert rules_for({"lqdtRto": "110"})["S5"].status == CAUTION


def test_kdic_client_reads_json_and_xml_error():
    class Res:
        def __init__(self, text, status=200):
            self.text, self.status_code = text, status

    class Session:
        def __init__(self, text, status=200):
            self.text, self.status, self.params, self.url = text, status, None, None

        def get(self, url, params, timeout):
            self.params, self.url = params, url
            return Res(self.text, self.status)

    ok = Session('{"response":{"body":{"items":{"item":[{"finIstNm":"OK저축은행","finIstCd":"0100"}]}}}}')
    rows = sv.KdicClient("secret", session=ok).quarter("202609")
    assert rows[0]["finIstNm"] == "OK저축은행" and ok.params["ym"] == "202609"
    assert ok.url.endswith("/GetSavingsBankFinanceService/getFinanceStateList")  # 기능 이름까지 붙여야 함
    with pytest.raises(sv.KdicError, match="HTTP 404") as err:
        sv.KdicClient("secret", session=Session("Not Found", 404)).quarter("202609")
    assert "secret" not in str(err.value)
    bad = Session("<OpenAPI_ServiceResponse><cmmMsgHeader><returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR"
                  "</returnAuthMsg><returnReasonCode>30</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>")
    with pytest.raises(sv.KdicError, match="활용신청"):
        sv.KdicClient("secret", session=bad).quarter("202609")


# ---------------------------------------------------------------- 회사 화면
def data_4q(mine=None):
    return {ym: bank_rows(ym, mine or {}) for ym in ("202606", "202603", "202512", "202509")}  # 9월말은 아직 없음


def test_savings_bank_uses_savings_rules_not_general(tmp_path):
    kdic = FakeKdic(data_4q({"nplRto": "30"}))
    data = overview(fin_app(tmp_path, kdic))
    ids = [r.rule_id for r in data["rules"]]
    assert ids[:5] == ["S1", "S2", "S3", "S4", "S5"] and not any(i in ids for i in ("R1", "R2", "R3", "R4", "R5"))
    assert data["financial"]["kind"] == "savings" and data["analysis"] == []
    assert data["financial"]["view"]["bank"]["name"] == "OK저축은행"
    assert [q["ym"] for q in data["financial"]["view"]["quarters"]] == ["202606", "202603", "202512", "202509"]
    assert data["grade"]["model"] == "savings" and data["grade"]["z_score"] is None
    assert data["grade"]["label"] == "관심"  # S2 경고 3점


def test_savings_bank_bis_breach_is_danger(tmp_path):
    data = overview(fin_app(tmp_path, FakeKdic(data_4q({"bisTotCptRto": "7.2"}))))
    assert data["grade"]["label"] == "위험" and data["grade"]["immediate"]


def test_savings_page_shows_card(tmp_path):
    app = fin_app(tmp_path, FakeKdic(data_4q()))
    html = app.test_client().get(f"/company/{SAVINGS}").get_data(as_text=True)
    assert "저축은행 건전성 지표" in html and "BIS 총자본비율" in html and "26.06" in html
    assert "Altman Z''-Score" not in html.split('id="savings"')[0].split("grade-card")[1]
    assert "동종업계 비교" not in html and "감사보고서에서 재무제표 추출" not in html
    assert "직접 고르기" in html  # 로그인 없는 내 컴퓨터 = 관리자


def test_missing_key_shows_reason(tmp_path):
    data = overview(fin_app(tmp_path, None))
    s_rules = [r for r in data["rules"] if r.rule_id.startswith("S")]
    assert all(r.status == UNKNOWN for r in s_rules) and "DATA_GO_KR_KEY" in s_rules[0].detail


def test_api_error_is_shown_not_crash(tmp_path):
    app = fin_app(tmp_path, FakeKdic({}, fail=True))
    html = app.test_client().get(f"/company/{SAVINGS}").get_data(as_text=True)
    assert "SERVICE_KEY_IS_NOT_REGISTERED_ERROR" in html


def test_unmatched_name_then_manual_match(tmp_path):
    data = {ym: [dict(r, finIstNm=r["finIstNm"].replace("OK저축은행", "오케이에프앤아이저축")) for r in rows]
            for ym, rows in data_4q().items()}
    app = fin_app(tmp_path, FakeKdic(data))
    first = overview(app)
    assert first["financial"]["view"]["error"] and first["financial"]["view"]["candidates"]
    client = app.test_client()
    client.get(f"/company/{SAVINGS}")
    with client.session_transaction() as s:
        token = s["csrf"]
    res = client.post(f"/company/{SAVINGS}/savings-match", data={"fin_cd": "0100", "csrf_token": token})
    assert res.status_code == 302 and res.headers["Location"].endswith("#savings")
    after = overview(app)
    assert after["financial"]["view"]["bank"]["code"] == "0100" and after["financial"]["view"]["manual"]


def test_other_financial_company_is_excluded(tmp_path):
    app = fin_app(tmp_path, FakeKdic(data_4q()))
    with app.app_context():
        data = app.extensions["service"].company_overview(BANK, TODAY)
    assert data["grade"]["label"] == "평가 제외" and data["grade"]["level"] == 0
    assert all(r.category != "재무" for r in data["rules"]) and data["financial"]["kind"] == "other"
    html = app.test_client().get(f"/company/{BANK}").get_data(as_text=True)
    assert "금융회사 안내" in html and "평가 제외" in html


def test_bank_with_own_default_is_still_danger(tmp_path):
    class DefaultDart(FinDart):
        def list_filings(self, corp_code, begin, end):
            return [{"rcept_dt": "20261101", "report_nm": "부도발생", "flr_nm": "테스트은행", "rcept_no": "20261101000999"}]
    app = fin_app(tmp_path, FakeKdic(data_4q()))
    app.extensions["service"].client = DefaultDart()
    with app.app_context():
        data = app.extensions["service"].company_overview(BANK, TODAY)
    assert data["grade"]["label"] == "위험"


def test_quarter_data_is_cached(tmp_path):
    kdic = FakeKdic(data_4q())
    app = fin_app(tmp_path, kdic)
    overview(app)
    n = len(kdic.calls)
    overview(app)
    assert len(kdic.calls) == n  # 두 번째는 저장해 둔 값(빈 분기도 하루 저장)


def test_report_blocks_include_savings_quarters(tmp_path):
    from app.risk_report import company_blocks
    data = overview(fin_app(tmp_path, FakeKdic(data_4q())))
    data["filings"] = [dict(f, date=f.get("date", ""), title=f.get("title", ""), url=None) for f in data["filings"]]
    blocks = {b.id: b for b in company_blocks(data)}
    assert "S-202606" in blocks and any("BIS 총자본비율" in line for line in blocks["S-202606"].lines)
    assert "Altman" in " ".join(blocks["G-위험등급"].lines) and "R1~R5" in " ".join(blocks["G-위험등급"].lines)


# ---------------------------------------------------------------- 저축은행 전체 화면(/savings)
class AnyQuarterKdic(FakeKdic):
    """어느 분기를 물어도 자료를 주는 가짜(테스트 날짜와 상관없이 동작). 분기가 지날수록 OK저축은행 연체율 상승."""
    def __init__(self, mine=None):
        super().__init__({})
        self.mine = mine or {}

    def quarter(self, ym):
        self.calls.append(ym)
        bad = {"ovduRt": str(5 + (int(ym) % 100) / 3)}
        rows = bank_rows(ym, {**bad, **self.mine})
        rows[0]["bisTotCptRto"] = "6.5"   # 가나0저축은행: BIS 규제비율 미만 → 위험
        rows[0]["totAstAmt"] = "900000"
        return rows


def test_bank_list_sorted_by_risk(tmp_path):
    app = fin_app(tmp_path, AnyQuarterKdic())
    with app.app_context():
        app.extensions["service"].ensure_corp_codes()
    html = app.test_client().get("/savings").get_data(as_text=True)
    assert "저축은행 건전성" in html and "21곳" in html
    first_row = html.split("<tbody>")[1].split("</tr>")[0]
    assert "가나0저축은행" in first_row and "위험" in first_row
    assert f"/company/{SAVINGS}" in html  # DART의 '오케이저축은행'과 이름으로 연결
    assert "1억 원" in html and "출자금" in html


def test_bank_list_search_and_sort(tmp_path):
    client = fin_app(tmp_path, AnyQuarterKdic()).test_client()
    html = client.get("/savings?q=ok").get_data(as_text=True)
    body = html.split("<tbody>")[1]
    assert "OK저축은행" in body and "가나1저축은행" not in body
    html = client.get("/savings?sort=assets").get_data(as_text=True)
    assert ">OK저축은행</a>" in html.split("<tbody>")[1].split("</tr>")[0]  # 자산 13조로 가장 큼
    assert client.get("/savings?sort=zzz").status_code == 200


def test_bank_detail_page(tmp_path):
    client = fin_app(tmp_path, AnyQuarterKdic()).test_client()
    html = client.get("/savings/0000").get_data(as_text=True)
    assert "가나0저축은행" in html and "위험" in html and "BIS 총자본비율" in html and "규제비율 7% 미만" in html
    assert "직접 고르기" not in html  # 연결 고르기는 기업 화면에서만
    assert client.get("/savings/9999").status_code == 404
    assert client.get("/savings/bad!code").status_code == 404


def test_bank_list_without_key(tmp_path):
    html = fin_app(tmp_path, None).test_client().get("/savings").get_data(as_text=True)
    assert "DATA_GO_KR_KEY" in html


def test_bank_overview_delta():
    recent = [(ym, bank_rows(ym, {"ovduRt": v})) for ym, v in (("202606", "9.0"), ("202603", "7.5"))]
    data = sv.bank_overview(recent, "ovdu")
    ok = next(b for b in data["banks"] if b["code"] == "0100")
    assert ok["delta"]["ovduRt"] == pytest.approx(1.5) and data["prev_ym"] == "202603"
    assert sum(data["counts"].values()) == data["total"] == 21


def test_bank_detail_arrows_go_to_indicator_rows(tmp_path):
    html = fin_app(tmp_path, AnyQuarterKdic()).test_client().get("/savings/0000").get_data(as_text=True)
    hrefs = re.findall(r'class="jump" href="#([^"]+)"', html)
    assert "sbrow-bisTotCptRto" in hrefs and "sbrow-lqdtRto" in hrefs and len(hrefs) == 5  # S1~S5 모두
    assert all(f'id="{h}"' in html for h in hrefs)
