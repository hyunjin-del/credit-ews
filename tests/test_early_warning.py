"""조기경보 규칙과 위험 등급이 기준대로 판정되는지 확인하는 테스트입니다."""
from datetime import date

import pytest

from app import create_app
from app.early_warning import (
    CAUTION, OK, UNKNOWN, WARN, altman_z_double_prime, evaluate_rules, expected_periodic_reports,
    risk_grade, rule_audit_opinion, rule_business_status, rule_capital_impairment, rule_debt_ratio,
    rule_distress_events, rule_frequent_funding, rule_interest_coverage, rule_largest_shareholder_change,
    rule_late_periodic_reports, rule_operating_cash_flow, rule_revenue_drop, z_zone,
)
from tests.conftest import FakeNtsClient

EOK = 10**8


def year(y, items=None, **ratios):
    base = {"interest_coverage": None, "debt_ratio": None, "operating_cash_flow": None, "revenue_growth": None}
    base.update(ratios)
    return {"year": y, "fs_div": "CFS", "items": items or {}, "ratios": base, "notes": []}


def filing(title, d="2026-10-01"):
    return {"date": d, "title": title, "url": "https://dart.example/" + title}


# ---------- 재무 규칙 ----------
@pytest.mark.parametrize("equity,capital,expected", [
    (-1, 100, WARN), (0, 100, WARN), (60, 100, CAUTION), (100, 100, OK), (None, 100, UNKNOWN),
])
def test_capital_impairment(equity, capital, expected):
    r = rule_capital_impairment([year(2025, {"total_equity": equity, "issued_capital": capital})])
    assert r.status == expected


def test_capital_impairment_rate_in_detail():
    r = rule_capital_impairment([year(2025, {"total_equity": 750 * EOK, "issued_capital": 1000 * EOK})])
    assert "25%" in r.detail


def test_interest_coverage_three_years_is_warning_two_is_caution():
    three_bad = [year(2023, interest_coverage=0.5), year(2024, interest_coverage=0.2), year(2025, interest_coverage=-1)]
    assert rule_interest_coverage(three_bad).status == WARN
    latest_only = [year(2023, interest_coverage=3), year(2024, interest_coverage=0.9), year(2025, interest_coverage=0.8)]
    assert rule_interest_coverage(latest_only).status == CAUTION
    recovered = [year(2023, interest_coverage=0.5), year(2024, interest_coverage=0.5), year(2025, interest_coverage=1.5)]
    assert rule_interest_coverage(recovered).status == OK


@pytest.mark.parametrize("ratio,expected", [(150, OK), (200, OK), (200.1, CAUTION), (400, CAUTION), (401, WARN), (None, UNKNOWN)])
def test_debt_ratio_boundaries(ratio, expected):
    assert rule_debt_ratio([year(2025, debt_ratio=ratio)]).status == expected


def test_operating_cash_flow():
    assert rule_operating_cash_flow([year(2024, operating_cash_flow=-1), year(2025, operating_cash_flow=-2)]).status == WARN
    assert rule_operating_cash_flow([year(2024, operating_cash_flow=5), year(2025, operating_cash_flow=-2)]).status == CAUTION
    assert rule_operating_cash_flow([year(2024, operating_cash_flow=-5), year(2025, operating_cash_flow=2)]).status == OK


def test_revenue_drop():
    assert rule_revenue_drop([year(2024, revenue_growth=-35), year(2025, revenue_growth=-31)]).status == WARN
    assert rule_revenue_drop([year(2024, revenue_growth=5), year(2025, revenue_growth=-30)]).status == CAUTION
    assert rule_revenue_drop([year(2024, revenue_growth=-50), year(2025, revenue_growth=-10)]).status == OK


# ---------- 공시 규칙 ----------
def test_audit_opinion_non_clean_is_warning():
    rows = [{"bsns_year": "제10기(당기)", "adtor": "가회계법인", "adt_opinion": "의견거절"}]
    r = rule_audit_opinion(rows)
    assert r.status == WARN and "의견거절" in r.detail


def test_audit_opinion_going_concern_is_warning_even_if_clean():
    rows = [{"bsns_year": "제10기(당기)", "adtor": "가회계법인", "adt_opinion": "적정", "emphs_matter": "계속기업 관련 중요한 불확실성"}]
    assert rule_audit_opinion(rows).status == WARN


def test_auditor_change_is_caution_and_name_variants_are_same():
    changed = [{"bsns_year": "당기", "adtor": "나회계법인", "adt_opinion": "적정"},
               {"bsns_year": "전기", "adtor": "가회계법인", "adt_opinion": "적정"}]
    assert rule_audit_opinion(changed).status == CAUTION
    same = [{"bsns_year": "당기", "adtor": "가 회계법인", "adt_opinion": "적정"},
            {"bsns_year": "전기", "adtor": "가회계법인", "adt_opinion": "적정"}]
    assert rule_audit_opinion(same).status == OK


def test_audit_opinion_missing_is_unknown():
    assert rule_audit_opinion(None).status == UNKNOWN


def test_shareholder_change_counts_and_ignores_corrections():
    assert rule_largest_shareholder_change([filing("최대주주변경")]).status == CAUTION
    two = [filing("최대주주변경"), filing("최대주주변경을수반하는주식양수도계약체결")]
    assert rule_largest_shareholder_change(two).status == WARN
    with_correction = [filing("최대주주변경"), filing("[기재정정]최대주주변경")]
    assert rule_largest_shareholder_change(with_correction).status == CAUTION


def test_frequent_funding_thresholds():
    titles = ["주요사항보고서(유상증자결정)", "전환사채권발행결정", "신주인수권부사채권발행결정", "교환사채권발행결정", "전환사채권발행결정"]
    assert rule_frequent_funding([filing(t) for t in titles[:2]]).status == OK
    assert rule_frequent_funding([filing(t) for t in titles[:3]]).status == CAUTION
    assert rule_frequent_funding([filing(t) for t in titles]).status == WARN


def test_distress_events():
    r = rule_distress_events([filing("회생절차개시신청")])
    assert r.status == WARN and r.immediate_danger
    assert rule_distress_events([filing("소송등의제기ㆍ신청")]).status == CAUTION
    assert rule_distress_events([filing("분기보고서 (2026.09)")]).status == OK


def test_subsidiary_and_suspension_are_warning_but_not_immediate():
    """종속회사의 회생·부도, 영업정지는 경고(3점)지만 '즉시 위험'은 아님(2026-12-14 조정)."""
    for title in ("회생절차개시신청(종속회사의주요경영사항)", "주요사항보고서(영업정지)",
                  "주권매매거래정지 (중요한 영업정지)", "부도발생(종속회사의주요경영사항)"):
        r = rule_distress_events([filing(title)])
        assert r.status == WARN and not r.immediate_danger, title
    r = rule_distress_events([filing("주요사항보고서(영업정지)"), filing("주요사항보고서(회생절차개시신청)")])
    assert r.status == WARN and r.immediate_danger  # 회사 자신의 회생이 있으면 즉시 위험


def test_expected_reports_in_december():
    expected = expected_periodic_reports(date(2026, 12, 8), "K")
    periods = {(k, p) for k, p, _ in expected}
    assert ("사업보고서", "(2025.12)") in periods
    assert ("분기보고서", "(2026.09)") in periods
    assert ("반기보고서", "(2026.06)") in periods
    assert ("분기보고서", "(2026.03)") in periods
    assert not any(p == "(2024.12)" for _, p in periods)  # 1년도 더 지난 것은 보지 않음


def test_late_reports():
    info = {"corp_cls": "K", "acc_mt": "12"}
    today = date(2026, 12, 8)
    all_filed = [filing(t) for t in ["사업보고서 (2025.12)", "분기보고서 (2026.03)", "반기보고서 (2026.06)", "분기보고서 (2026.09)"]]
    assert rule_late_periodic_reports(all_filed, info, today).status == OK
    assert rule_late_periodic_reports(all_filed[:-1], info, today).status == CAUTION
    assert rule_late_periodic_reports(all_filed[:2], info, today).status == WARN
    assert rule_late_periodic_reports([], {"corp_cls": "E", "acc_mt": "12"}, today).status == UNKNOWN


def test_konex_only_needs_annual_report():
    info = {"corp_cls": "N", "acc_mt": "12"}
    assert rule_late_periodic_reports([filing("사업보고서 (2025.12)")], info, date(2026, 12, 8)).status == OK


def test_business_status():
    assert rule_business_status({"code": "01", "label": "계속사업자"}).status == OK
    closed = rule_business_status({"code": "03", "label": "폐업자", "end_date": "20261130"})
    assert closed.status == WARN and closed.immediate_danger
    assert rule_business_status(None).status == UNKNOWN


# ---------- 위험 등급 ----------
def test_altman_z_double_prime_formula():
    items = {"current_assets": 300, "current_liabilities": 100, "retained_earnings": 200, "operating_income": 50,
             "total_assets": 1000, "total_equity": 500, "total_liabilities": 500}
    z = altman_z_double_prime(items)
    assert z == pytest.approx(6.56 * 0.2 + 3.26 * 0.2 + 6.72 * 0.05 + 1.05 * 1.0)
    assert altman_z_double_prime({**items, "retained_earnings": None}) is None


@pytest.mark.parametrize("z,zone,points", [(None, "계산 불가", 0), (0.5, "위험 구간", 3), (1.1, "회색 구간", 1), (2.6, "회색 구간", 1), (3.0, "안전 구간", 0)])
def test_z_zones(z, zone, points):
    assert z_zone(z) == (zone, points)


def _rules(**statuses):
    """원하는 규칙 판정만 바꾼 11개 규칙 결과를 만듭니다."""
    rules = evaluate_rules([], [], None, {}, {"code": "01", "label": "계속사업자"}, date(2026, 12, 8))
    for r in rules:
        r.status = statuses.get(r.rule_id, OK)
    return rules


@pytest.mark.parametrize("statuses,label", [
    ({}, "정상"),
    ({"R7": CAUTION}, "정상"),
    ({"R7": CAUTION, "R8": CAUTION}, "관심"),
    ({"R3": WARN}, "관심"),
    ({"R3": WARN, "R7": CAUTION}, "주의"),
    ({"R3": WARN, "R4": WARN, "R7": CAUTION}, "위험"),
])
def test_grade_thresholds(statuses, label):
    assert risk_grade(_rules(**statuses), [])["label"] == label


def test_marginal_company_is_not_counted_twice():
    """한계기업(R2 경고)은 규칙 점수 3점만. 예전의 +3 가중은 2026-12-14 백테스트 결과로 없앰."""
    grade = risk_grade(_rules(R2=WARN), [])
    assert grade["score"] == 3 and grade["label"] == "관심"
    assert not any("가중" in r for r in grade["reasons"])


def test_immediate_danger_overrides_score():
    rules = _rules()
    rules[8].status, rules[8].immediate_danger = WARN, True  # R9 부도·회생
    grade = risk_grade(rules, [])
    assert grade["label"] == "위험" and grade["immediate"]


# ---------- 데모 회사 3곳 ----------
@pytest.mark.parametrize("corp_code,label", [("99000001", "정상"), ("99000003", "관심"), ("99000002", "위험")])
def test_demo_companies_have_distinct_grades(demo_app, corp_code, label):
    data = demo_app.extensions["service"].company_overview(corp_code)
    assert data["grade"]["label"] == label
    assert len(data["rules"]) == 11


def test_live_mode_closed_business_is_danger(tmp_path, fake_client):
    app = create_app({"DEMO_MODE": False, "DART_API_KEY": "k", "DATABASE_PATH": str(tmp_path / "x.sqlite3"),
                      "DART_CLIENT": fake_client, "NTS_CLIENT": FakeNtsClient("03")})
    data = app.extensions["service"].company_overview("00126380", today=date(2026, 12, 8))
    r11 = next(r for r in data["rules"] if r.rule_id == "R11")
    assert r11.status == WARN and "폐업" in r11.detail
    assert data["grade"]["label"] == "위험"


def test_live_mode_without_nts_key_marks_rule_unknown(live_app):
    data = live_app.extensions["service"].company_overview("00126380", today=date(2026, 12, 8))
    r11 = next(r for r in data["rules"] if r.rule_id == "R11")
    assert r11.status == UNKNOWN and "NTS_API_KEY" in r11.detail
