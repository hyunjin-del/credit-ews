"""테스트에서 같이 쓰는 준비물(fixture)입니다."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# .env에 로그인 계정을 적어 두었더라도 테스트는 로그인 없이 시작합니다.
os.environ["SITE_USERS"] = ""
os.environ.pop("RENDER", None)
# .env의 실제 키·DB 주소도 테스트에서는 비웁니다(진짜 API·Neon을 부르지 않게, 누구 컴퓨터에서나 같은 결과).
# 이미 있는 환경변수는 load_dotenv가 덮어쓰지 않으므로 빈 값으로 먼저 넣어 둡니다.
for _key in ("DART_API_KEY", "NTS_API_KEY", "DATA_GO_KR_KEY", "ECOS_API_KEY", "ANTHROPIC_API_KEY",
             "MONITOR_TOKEN", "DATABASE_URL", "SECRET_KEY", "AI_MONTHLY_BUDGET_USD"):
    os.environ[_key] = ""

from app import create_app  # noqa: E402
from app.dart_client import NoDataError  # noqa: E402


def make_rows(revenue, op_income, liabilities, equity, extra=None):
    """DART 재무제표 응답과 같은 모양의 테스트용 행을 만듭니다(단위: 원)."""
    rows = [
        {"sj_div": "IS", "account_id": "ifrs-full_Revenue", "account_nm": "매출액", "thstrm_amount": str(revenue)},
        {"sj_div": "IS", "account_id": "dart_OperatingIncomeLoss", "account_nm": "영업이익", "thstrm_amount": str(op_income)},
        {"sj_div": "BS", "account_id": "ifrs-full_Liabilities", "account_nm": "부채총계", "thstrm_amount": str(liabilities)},
        {"sj_div": "BS", "account_id": "ifrs-full_Equity", "account_nm": "자본총계", "thstrm_amount": str(equity)},
        {"sj_div": "BS", "account_id": "ifrs-full_Assets", "account_nm": "자산총계", "thstrm_amount": str(liabilities + equity)},
    ]
    return rows + (extra or [])


class FakeDartClient:
    """실제 DART 대신 정해진 값을 돌려주는 가짜 클라이언트. 호출 횟수도 셉니다."""

    def __init__(self):
        self.calls = []

    def download_corp_codes(self):
        self.calls.append("corp_codes")
        return [
            {"corp_code": "00126380", "corp_name": "테스트전자", "stock_code": "005930", "modify_date": "20260101"},
            {"corp_code": "00000002", "corp_name": "테스트전자서비스", "stock_code": None, "modify_date": "20260101"},
        ]

    def get_company(self, corp_code):
        self.calls.append(("company", corp_code))
        if corp_code != "00126380":
            raise NoDataError("013")
        return {"corp_code": corp_code, "corp_name": "테스트전자", "corp_cls": "Y", "stock_code": "005930",
                "ceo_nm": "홍길동", "acc_mt": "12", "bizr_no": "1234567890", "est_dt": "19690113", "induty_code": "264"}

    def list_filings(self, corp_code, begin, end):
        self.calls.append(("filings", corp_code))
        return [{"rcept_dt": "20261101", "report_nm": "분기보고서 (2026.09)", "flr_nm": "테스트전자", "rcept_no": "20261101000123"}]

    def get_financial_statements(self, corp_code, year, report="annual", fs_div="CFS"):
        self.calls.append(("fs", year, fs_div))
        if fs_div == "CFS" and year == 2025:
            return make_rows(1_200 * 10**8, 120 * 10**8, 500 * 10**8, 1_000 * 10**8)
        if fs_div == "OFS" and year in (2024, 2023, 2022):
            return make_rows(1_000 * 10**8, 80 * 10**8, 600 * 10**8, 900 * 10**8)
        raise NoDataError("013")

    def get_audit_opinion(self, corp_code, year, report="annual"):
        self.calls.append(("audit", year))
        return [
            {"bsns_year": "제57기(당기)", "adtor": "테스트회계법인", "adt_opinion": "적정", "emphs_matter": "-"},
            {"bsns_year": "제56기(전기)", "adtor": "테스트회계법인", "adt_opinion": "적정", "emphs_matter": "-"},
        ]


    def get_multi_accounts(self, corp_codes, year, report="annual"):
        self.calls.append(("multi", tuple(corp_codes), year))
        return []


class FakeNtsClient:
    def __init__(self, code="01"):
        self.code = code

    def business_status(self, bizr_no):
        labels = {"01": "계속사업자", "02": "휴업자", "03": "폐업자"}
        return {"code": self.code, "label": labels[self.code], "end_date": "20261130" if self.code == "03" else ""}


# 기존 화면 테스트는 로그인 없이 돌립니다(로그인은 tests/test_auth.py에서 따로 확인).
NO_LOGIN = {"SITE_USERS": "", "ON_RENDER": False}


@pytest.fixture
def demo_app(tmp_path):
    app = create_app({"DEMO_MODE": True, "DART_API_KEY": "", "DATABASE_PATH": str(tmp_path / "demo.sqlite3"),
                      **NO_LOGIN})
    app.config["TESTING"] = True
    return app


@pytest.fixture
def fake_client():
    return FakeDartClient()


@pytest.fixture
def live_app(tmp_path, fake_client):
    app = create_app({
        "DEMO_MODE": False, "DART_API_KEY": "test-key",
        "DATABASE_PATH": str(tmp_path / "live.sqlite3"), "DART_CLIENT": fake_client, **NO_LOGIN,
    })
    app.config["TESTING"] = True
    return app
