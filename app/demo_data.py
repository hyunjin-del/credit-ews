"""데모 모드에서 쓰는 가상 회사 데이터입니다.

DART API 키가 없어도 화면을 확인할 수 있도록 만든 '연습용 가짜 데이터'입니다.
회사 이름, 숫자, 공시 모두 실제와 관계없는 가상의 값이며, 이름 끝에 (가상)을 붙였습니다.
연도는 실행하는 해를 기준으로 자동으로 맞춰집니다.
"""
from datetime import date, timedelta

_THIS_YEAR = date.today().year
_YEARS = [_THIS_YEAR - 4, _THIS_YEAR - 3, _THIS_YEAR - 2, _THIS_YEAR - 1]  # 오래된 해 → 최근 해

EOK = 100_000_000  # 1억 원

# 회사별 4개년 숫자(단위: 억 원). 순서는 _YEARS와 같습니다.
_RAW = {
    "99000001": {  # 재무가 건전한 회사
        "revenue": [4200, 4650, 5100, 5480],
        "operating_income": [380, 430, 470, 520],
        "net_income": [290, 330, 360, 400],
        "interest_expense": [22, 20, 19, 18],
        "total_assets": [5200, 5600, 6050, 6500],
        "total_liabilities": [2100, 2150, 2200, 2250],
        "total_equity": [3100, 3450, 3850, 4250],
        "current_assets": [2600, 2800, 3050, 3300],
        "current_liabilities": [1300, 1320, 1350, 1380],
        "issued_capital": [500, 500, 500, 500],
        "short_borrowings": [300, 280, 260, 240],
        "long_borrowings": [400, 380, 350, 320],
        "operating_cash_flow": [420, 470, 510, 560],
        "retained_earnings": [1800, 2100, 2450, 2850],
    },
    "99000002": {  # 재무가 나빠지고 있는 회사
        "revenue": [3800, 3400, 2700, 2150],
        "operating_income": [150, 40, -120, -210],
        "net_income": [60, -80, -260, -390],
        "interest_expense": [95, 120, 150, 180],
        "total_assets": [6100, 6300, 6200, 5900],
        "total_liabilities": [4300, 4700, 4950, 5150],
        "total_equity": [1800, 1600, 1250, 750],
        "current_assets": [2400, 2200, 1900, 1500],
        "current_liabilities": [2300, 2600, 2900, 3200],
        "issued_capital": [1000, 1000, 1000, 1000],
        "short_borrowings": [1400, 1700, 1950, 2200],
        "long_borrowings": [1100, 1200, 1250, 1300],
        "operating_cash_flow": [120, -60, -180, -240],
        "retained_earnings": [600, 520, 260, -130],
    },
    "99000003": {  # 보통 수준의 회사
        "revenue": [1500, 1580, 1620, 1700],
        "operating_income": [75, 70, 62, 68],
        "net_income": [45, 40, 33, 38],
        "interest_expense": [28, 31, 35, 36],
        "total_assets": [1900, 1980, 2050, 2120],
        "total_liabilities": [1150, 1200, 1250, 1290],
        "total_equity": [750, 780, 800, 830],
        "current_assets": [820, 840, 850, 880],
        "current_liabilities": [760, 790, 820, 840],
        "issued_capital": [200, 200, 200, 200],
        "short_borrowings": [380, 400, 430, 440],
        "long_borrowings": [250, 260, 270, 270],
        "operating_cash_flow": [90, 60, 55, 80],
        "retained_earnings": [300, 330, 355, 385],
    },
}

# DART 재무제표 응답과 같은 모양(sj_div, account_id, account_nm, thstrm_amount)으로 바꾸는 규칙
_ROW_SPEC = [
    ("revenue", "IS", "ifrs-full_Revenue", "매출액"),
    ("operating_income", "IS", "dart_OperatingIncomeLoss", "영업이익(손실)"),
    ("net_income", "IS", "ifrs-full_ProfitLoss", "당기순이익(손실)"),
    ("interest_expense", "IS", "ifrs-full_FinanceCosts", "금융비용"),
    ("total_assets", "BS", "ifrs-full_Assets", "자산총계"),
    ("total_liabilities", "BS", "ifrs-full_Liabilities", "부채총계"),
    ("total_equity", "BS", "ifrs-full_Equity", "자본총계"),
    ("current_assets", "BS", "ifrs-full_CurrentAssets", "유동자산"),
    ("current_liabilities", "BS", "ifrs-full_CurrentLiabilities", "유동부채"),
    ("issued_capital", "BS", "ifrs-full_IssuedCapital", "자본금"),
    ("short_borrowings", "BS", "ifrs-full_ShortTermBorrowings", "단기차입금"),
    ("long_borrowings", "BS", "ifrs-full_LongtermBorrowings", "장기차입금"),
    ("operating_cash_flow", "CF", "ifrs-full_CashFlowsFromUsedInOperatingActivities", "영업활동현금흐름"),
    ("retained_earnings", "BS", "ifrs-full_RetainedEarnings", "이익잉여금(결손금)"),
]


def _rows_for(raw: dict, index: int) -> list[dict]:
    return [
        {
            "sj_div": sj,
            "account_id": account_id,
            "account_nm": name,
            "account_detail": "-",
            "thstrm_amount": str(int(raw[key][index] * EOK)),
        }
        for key, sj, account_id, name in _ROW_SPEC
    ]


FINANCIALS = {
    corp_code: {year: _rows_for(raw, i) for i, year in enumerate(_YEARS)}
    for corp_code, raw in _RAW.items()
}

CORPS = [
    {"corp_code": "99000001", "corp_name": "한빛정밀(가상)", "stock_code": "990001", "modify_date": ""},
    {"corp_code": "99000002", "corp_name": "새벽건설(가상)", "stock_code": "990002", "modify_date": ""},
    {"corp_code": "99000003", "corp_name": "푸른식품(가상)", "stock_code": None, "modify_date": ""},
]

COMPANIES = {
    "99000001": {
        "corp_code": "99000001", "corp_name": "한빛정밀(가상)", "stock_code": "990001",
        "ceo_nm": "김가상", "corp_cls": "Y", "induty_code": "29", "adres": "가상시 가상구 1",
        "est_dt": "19950301", "acc_mt": "12", "bizr_no": "0000000001", "hm_url": "",
    },
    "99000002": {
        "corp_code": "99000002", "corp_name": "새벽건설(가상)", "stock_code": "990002",
        "ceo_nm": "이가상", "corp_cls": "K", "induty_code": "41", "adres": "가상시 가상구 2",
        "est_dt": "20030715", "acc_mt": "12", "bizr_no": "0000000002", "hm_url": "",
    },
    "99000003": {
        "corp_code": "99000003", "corp_name": "푸른식품(가상)", "stock_code": "",
        "ceo_nm": "박가상", "corp_cls": "E", "induty_code": "10", "adres": "가상시 가상구 3",
        "est_dt": "20100110", "acc_mt": "12", "bizr_no": "0000000003", "hm_url": "",
    },
}


def _filing(days_ago: int, title: str, n: int) -> dict:
    day = date.today() - timedelta(days=days_ago)
    return {
        "rcept_dt": day.strftime("%Y%m%d"),
        "report_nm": title,
        "flr_nm": "가상 공시자",
        "rcept_no": f"{day.strftime('%Y%m%d')}9{n:05d}",
    }


_LAST = _THIS_YEAR - 1
FILINGS = {
    "99000001": [
        _filing(20, f"분기보고서 ({_THIS_YEAR}.09)", 1),
        _filing(110, f"반기보고서 ({_THIS_YEAR}.06)", 2),
        _filing(200, f"분기보고서 ({_THIS_YEAR}.03)", 3),
        _filing(250, f"사업보고서 ({_LAST}.12)", 4),
        _filing(300, "현금ㆍ현물배당결정", 5),
    ],
    "99000002": [
        _filing(18, f"분기보고서 ({_THIS_YEAR}.09)", 18),
        _filing(112, f"반기보고서 ({_THIS_YEAR}.06)", 19),
        _filing(205, f"분기보고서 ({_THIS_YEAR}.03)", 20),
        _filing(12, "주요사항보고서(유상증자결정)", 11),
        _filing(35, "전환사채권발행결정", 12),
        _filing(60, "최대주주변경", 13),
        _filing(95, "전환사채권발행결정", 14),
        _filing(140, "소송등의제기ㆍ신청", 15),
        _filing(250, f"사업보고서 ({_LAST}.12)", 16),
        _filing(255, "감사보고서제출 (감사인 교체)", 17),
    ],
    "99000003": [
        _filing(75, "소송등의제기ㆍ신청", 22),
        _filing(240, f"감사보고서 ({_LAST}.12)", 21),
    ],
}

# 감사의견 (DART accnutAdtorNmNdAdtOpinion 응답과 같은 모양)
AUDIT = {
    "99000001": [
        {"bsns_year": "제31기(당기)", "adtor": "가상회계법인", "adt_opinion": "적정", "emphs_matter": "해당사항 없음"},
        {"bsns_year": "제30기(전기)", "adtor": "가상회계법인", "adt_opinion": "적정", "emphs_matter": "해당사항 없음"},
    ],
    "99000002": [
        {"bsns_year": "제23기(당기)", "adtor": "새가상회계법인", "adt_opinion": "적정",
         "emphs_matter": "계속기업 관련 중요한 불확실성"},
        {"bsns_year": "제22기(전기)", "adtor": "가상회계법인", "adt_opinion": "적정", "emphs_matter": "해당사항 없음"},
    ],
    "99000003": [
        {"bsns_year": "제16기(당기)", "adtor": "다른가상회계법인", "adt_opinion": "적정", "emphs_matter": "해당사항 없음"},
    ],
}

# 국세청 사업자 상태 (사업자등록번호 → 상태)
BUSINESS_STATUS = {
    "0000000001": {"code": "01", "label": "계속사업자", "end_date": ""},
    "0000000002": {"code": "01", "label": "계속사업자", "end_date": ""},
    "0000000003": {"code": "01", "label": "계속사업자", "end_date": ""},
}
