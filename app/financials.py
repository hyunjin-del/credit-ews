"""재무제표에서 필요한 숫자를 뽑고 재무비율을 계산하는 파일입니다.

AI는 여기서 아무것도 하지 않습니다. 비율 계산은 같은 숫자를 넣으면 언제나 같은 결과가 나와야 하므로
일반 코드로만 계산합니다.

DART 재무제표는 회사마다 계정 이름이 조금씩 다릅니다(예: "매출액", "수익(매출액)", "영업수익").
그래서 1순위로 국제 표준 계정 ID(account_id)로 찾고, 없으면 계정 이름으로 찾습니다.
"""
from dataclasses import dataclass, field

# 표준 항목 이름: (찾을 재무제표 종류, 계정 ID 목록, 계정 이름 목록)
# sj_div: BS=재무상태표, IS=손익계산서, CIS=포괄손익계산서, CF=현금흐름표
ACCOUNT_MAP: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    "revenue": (("IS", "CIS"), ("ifrs-full_Revenue",), ("매출액", "수익(매출액)", "영업수익", "매출")),
    "operating_income": (("IS", "CIS"), ("dart_OperatingIncomeLoss",), ("영업이익", "영업이익(손실)", "영업손실")),
    "net_income": (("IS", "CIS"), ("ifrs-full_ProfitLoss",), ("당기순이익", "당기순이익(손실)", "당기순손실")),
    "interest_expense": (("IS", "CIS"), ("ifrs-full_InterestExpense", "dart_InterestExpense"), ("이자비용",)),
    "finance_costs": (("IS", "CIS"), ("ifrs-full_FinanceCosts",), ("금융비용", "금융원가")),
    "total_assets": (("BS",), ("ifrs-full_Assets",), ("자산총계",)),
    "total_liabilities": (("BS",), ("ifrs-full_Liabilities",), ("부채총계",)),
    "total_equity": (("BS",), ("ifrs-full_Equity",), ("자본총계",)),
    "current_assets": (("BS",), ("ifrs-full_CurrentAssets",), ("유동자산",)),
    "current_liabilities": (("BS",), ("ifrs-full_CurrentLiabilities",), ("유동부채",)),
    "issued_capital": (("BS",), ("ifrs-full_IssuedCapital",), ("자본금",)),
    "retained_earnings": (
        ("BS",),
        ("ifrs-full_RetainedEarnings",),
        ("이익잉여금", "이익잉여금(결손금)", "결손금", "미처리결손금"),
    ),
    "operating_cash_flow": (
        ("CF",),
        ("ifrs-full_CashFlowsFromUsedInOperatingActivities",),
        ("영업활동현금흐름", "영업활동으로 인한 현금흐름", "영업활동으로인한현금흐름"),
    ),
}

# 차입금(이자가 붙는 빚)은 여러 계정을 더해서 구합니다.
BORROWING_ACCOUNTS: tuple[tuple[str, ...], tuple[str, ...]] = (
    (
        "ifrs-full_ShortTermBorrowings",
        "ifrs-full_LongtermBorrowings",
        "ifrs-full_CurrentPortionOfLongtermBorrowings",
        "ifrs-full_BondsIssued",
        "ifrs-full_CurrentPortionOfBondsIssued",
    ),
    ("단기차입금", "장기차입금", "유동성장기차입금", "유동성장기부채", "사채", "유동성사채"),
)

# 화면에 보여 줄 비율의 이름과 단위
RATIO_LABELS = {
    "debt_ratio": ("부채비율", "%"),
    "current_ratio": ("유동비율", "%"),
    "borrowing_dependency": ("차입금의존도", "%"),
    "interest_coverage": ("이자보상배율", "배"),
    "operating_margin": ("영업이익률", "%"),
    "revenue_growth": ("매출액 증가율", "%"),
    "operating_cash_flow": ("영업활동현금흐름", "억 원"),
}

ITEM_LABELS = {
    "revenue": "매출액",
    "operating_income": "영업이익",
    "net_income": "당기순이익",
    "total_assets": "자산총계",
    "total_liabilities": "부채총계",
    "total_equity": "자본총계",
    "current_assets": "유동자산",
    "current_liabilities": "유동부채",
    "borrowings": "차입금",
    "interest_expense": "이자비용",
    "operating_cash_flow": "영업활동현금흐름",
}


def parse_amount(value) -> float | None:
    """DART 금액 문자열("1,234", "-500", "")을 숫자로 바꿉니다. 비어 있으면 None."""
    if value is None:
        return None
    text = str(value).replace(",", "").strip()
    if text in ("", "-"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


@dataclass
class YearFinancials:
    """한 해의 재무 숫자. 단위는 원."""
    year: int
    fs_div: str                       # "CFS"(연결) 또는 "OFS"(별도)
    items: dict[str, float | None] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)  # 계산할 때 쓴 대체값 등 참고 사항


def _is_top_level(row: dict) -> bool:
    """자본변동표의 세부 칸(account_detail)처럼 합계가 아닌 행은 건너뜁니다."""
    detail = (row.get("account_detail") or "").strip()
    return detail in ("", "-")


def _find(rows: list[dict], sj_divs, account_ids, names) -> float | None:
    candidates = [r for r in rows if r.get("sj_div") in sj_divs and _is_top_level(r)]
    for row in candidates:  # 1순위: 표준 계정 ID
        if row.get("account_id") in account_ids:
            value = parse_amount(row.get("thstrm_amount"))
            if value is not None:
                return value
    for row in candidates:  # 2순위: 계정 이름(공백 제거 후 비교)
        name = (row.get("account_nm") or "").replace(" ", "")
        if name in {n.replace(" ", "") for n in names}:
            value = parse_amount(row.get("thstrm_amount"))
            if value is not None:
                return value
    return None


def standardize(rows: list[dict], year: int, fs_div: str) -> YearFinancials:
    """DART 재무제표 응답(rows)에서 표준 항목을 뽑습니다. 금액은 당기(thstrm) 기준입니다."""
    result = YearFinancials(year=year, fs_div=fs_div)
    for key, (sj_divs, ids, names) in ACCOUNT_MAP.items():
        result.items[key] = _find(rows, sj_divs, ids, names)

    # 이자비용이 손익계산서에 따로 없으면 금융비용으로 대신합니다(금융비용은 이자 외 비용도 포함).
    if result.items.get("interest_expense") is None and result.items.get("finance_costs") is not None:
        result.items["interest_expense"] = result.items["finance_costs"]
        result.notes.append("이자비용 대신 금융비용을 사용함(이자 외 비용 포함, 이자보상배율이 낮게 나올 수 있음)")

    # 차입금 = 여러 차입 계정의 합
    ids, names = BORROWING_ACCOUNTS
    normalized_names = {n.replace(" ", "") for n in names}
    total, found = 0.0, False
    seen_names = set()
    for row in rows:
        if row.get("sj_div") != "BS" or not _is_top_level(row):
            continue
        name = (row.get("account_nm") or "").replace(" ", "")
        if row.get("account_id") in ids or name in normalized_names:
            if name in seen_names:  # 같은 계정이 두 번 나오면 한 번만 더합니다
                continue
            value = parse_amount(row.get("thstrm_amount"))
            if value is not None:
                total += value
                found = True
                seen_names.add(name)
    result.items["borrowings"] = total if found else None
    if not found:
        result.notes.append("차입금 계정을 찾지 못함(차입금의존도 계산 불가)")
    return result


def _div(a: float | None, b: float | None) -> float | None:
    if a is None or b is None or b == 0:
        return None
    return a / b


def compute_ratios(current: YearFinancials, previous: YearFinancials | None = None) -> dict[str, float | None]:
    """재무비율 7개를 계산합니다. 계산할 수 없으면 None."""
    it = current.items
    ratios: dict[str, float | None] = {}

    debt = _div(it.get("total_liabilities"), it.get("total_equity"))
    # 자본이 0 이하(완전자본잠식)이면 부채비율이 의미가 없으므로 계산하지 않습니다.
    if it.get("total_equity") is not None and it["total_equity"] <= 0:
        debt = None
    ratios["debt_ratio"] = debt * 100 if debt is not None else None

    cur = _div(it.get("current_assets"), it.get("current_liabilities"))
    ratios["current_ratio"] = cur * 100 if cur is not None else None

    dep = _div(it.get("borrowings"), it.get("total_assets"))
    ratios["borrowing_dependency"] = dep * 100 if dep is not None else None

    interest = it.get("interest_expense")
    ratios["interest_coverage"] = _div(it.get("operating_income"), abs(interest) if interest else None)

    margin = _div(it.get("operating_income"), it.get("revenue"))
    ratios["operating_margin"] = margin * 100 if margin is not None else None

    growth = None
    if previous is not None:
        prev_rev = previous.items.get("revenue")
        if prev_rev:  # 0이나 None이면 계산하지 않음
            growth = (it.get("revenue") - prev_rev) / abs(prev_rev) * 100 if it.get("revenue") is not None else None
    ratios["revenue_growth"] = growth

    ocf = it.get("operating_cash_flow")
    ratios["operating_cash_flow"] = ocf / 1e8 if ocf is not None else None  # 원 → 억 원
    return ratios


def build_analysis(years: list[YearFinancials]) -> list[dict]:
    """여러 해의 재무 숫자를 받아, 해마다 비율을 계산한 결과를 오래된 해부터 돌려줍니다."""
    years = sorted(years, key=lambda y: y.year)
    output = []
    for i, yf in enumerate(years):
        previous = years[i - 1] if i > 0 and years[i - 1].year == yf.year - 1 else None
        output.append({
            "year": yf.year,
            "fs_div": yf.fs_div,
            "items": yf.items,
            "ratios": compute_ratios(yf, previous),
            "notes": yf.notes,
        })
    return output


def format_number(value: float | None, unit: str = "") -> str:
    """화면 표시용: 1234.5 → "1,234.5". None이면 "—"."""
    if value is None:
        return "—"
    if unit in ("%", "배"):
        return f"{value:,.1f}{unit}"
    if unit == "억 원":
        return f"{value:,.0f}억 원"
    return f"{value:,.0f}"


def ratio_text(year_data: dict, key: str, unit: str) -> str:
    """화면 표시용 비율. 이자비용이 0(무차입)이라 이자보상배율을 계산할 수 없으면 '이자비용 없음'."""
    value = year_data["ratios"].get(key)
    if value is None and key == "interest_coverage" and year_data["items"].get("interest_expense") == 0:
        return "이자비용 없음"
    return format_number(value, unit)


def format_krw_eok(value: float | None) -> str:
    """원 단위를 억 원으로 바꿔 표시합니다."""
    if value is None:
        return "—"
    return f"{value / 1e8:,.0f}"
