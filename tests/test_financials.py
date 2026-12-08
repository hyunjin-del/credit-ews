"""재무비율 계산이 맞는지 확인하는 테스트입니다."""
import pytest

from app.financials import YearFinancials, build_analysis, compute_ratios, parse_amount, standardize
from tests.conftest import make_rows

EOK = 10**8


def test_parse_amount_handles_commas_blanks_and_negatives():
    assert parse_amount("1,234") == 1234
    assert parse_amount("-500") == -500
    assert parse_amount("") is None
    assert parse_amount("-") is None
    assert parse_amount(None) is None


def test_standardize_prefers_account_id_and_falls_back_to_name():
    rows = [
        {"sj_div": "IS", "account_id": "-표준계정코드 미사용-", "account_nm": "수익(매출액)", "thstrm_amount": "1000"},
        {"sj_div": "BS", "account_id": "ifrs-full_Assets", "account_nm": "자산 총계", "thstrm_amount": "5000"},
    ]
    yf = standardize(rows, 2025, "CFS")
    assert yf.items["revenue"] == 1000      # 이름으로 찾음
    assert yf.items["total_assets"] == 5000  # 계정 ID로 찾음


def test_standardize_ignores_equity_change_detail_rows():
    rows = [
        {"sj_div": "BS", "account_id": "ifrs-full_Equity", "account_nm": "자본총계", "account_detail": "이익잉여금", "thstrm_amount": "1"},
        {"sj_div": "BS", "account_id": "ifrs-full_Equity", "account_nm": "자본총계", "account_detail": "-", "thstrm_amount": "999"},
    ]
    assert standardize(rows, 2025, "CFS").items["total_equity"] == 999


def test_finance_costs_used_when_interest_expense_missing():
    rows = make_rows(1000, 100, 0, 1, extra=[
        {"sj_div": "IS", "account_id": "ifrs-full_FinanceCosts", "account_nm": "금융비용", "thstrm_amount": "40"},
    ])
    yf = standardize(rows, 2025, "CFS")
    assert yf.items["interest_expense"] == 40
    assert any("금융비용" in n for n in yf.notes)


def test_borrowings_are_summed():
    rows = make_rows(1000, 100, 600, 400, extra=[
        {"sj_div": "BS", "account_id": "ifrs-full_ShortTermBorrowings", "account_nm": "단기차입금", "thstrm_amount": "100"},
        {"sj_div": "BS", "account_id": "ifrs-full_LongtermBorrowings", "account_nm": "장기차입금", "thstrm_amount": "150"},
        {"sj_div": "BS", "account_id": "ifrs-full_BondsIssued", "account_nm": "사채", "thstrm_amount": "50"},
    ])
    yf = standardize(rows, 2025, "CFS")
    assert yf.items["borrowings"] == 300
    ratios = compute_ratios(yf)
    assert ratios["borrowing_dependency"] == pytest.approx(30.0)  # 300 / 1000


def test_core_ratios():
    yf = YearFinancials(2025, "CFS", items={
        "total_liabilities": 200, "total_equity": 100, "current_assets": 150, "current_liabilities": 100,
        "operating_income": 50, "interest_expense": 25, "revenue": 1000, "operating_cash_flow": 3 * EOK,
        "total_assets": 300, "borrowings": None,
    })
    prev = YearFinancials(2024, "CFS", items={"revenue": 800})
    r = compute_ratios(yf, prev)
    assert r["debt_ratio"] == pytest.approx(200.0)
    assert r["current_ratio"] == pytest.approx(150.0)
    assert r["interest_coverage"] == pytest.approx(2.0)
    assert r["operating_margin"] == pytest.approx(5.0)
    assert r["revenue_growth"] == pytest.approx(25.0)
    assert r["operating_cash_flow"] == pytest.approx(3.0)  # 억 원
    assert r["borrowing_dependency"] is None


def test_debt_ratio_not_computed_when_equity_is_zero_or_negative():
    yf = YearFinancials(2025, "CFS", items={"total_liabilities": 500, "total_equity": -10})
    assert compute_ratios(yf)["debt_ratio"] is None


def test_division_by_zero_returns_none():
    yf = YearFinancials(2025, "CFS", items={"current_assets": 10, "current_liabilities": 0, "revenue": 0, "operating_income": 5})
    r = compute_ratios(yf)
    assert r["current_ratio"] is None
    assert r["operating_margin"] is None


def test_growth_only_against_the_directly_previous_year():
    years = [
        YearFinancials(2022, "CFS", items={"revenue": 100}),
        YearFinancials(2024, "CFS", items={"revenue": 150}),  # 2023이 빠짐
        YearFinancials(2025, "CFS", items={"revenue": 300}),
    ]
    out = build_analysis(years)
    assert [o["year"] for o in out] == [2022, 2024, 2025]
    assert out[1]["ratios"]["revenue_growth"] is None  # 2023이 없으므로 계산 안 함
    assert out[2]["ratios"]["revenue_growth"] == pytest.approx(100.0)
