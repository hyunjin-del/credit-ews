"""설정 값을 한곳에 모아 둔 파일입니다.

.env 파일에 적은 값을 읽어 옵니다. DART_API_KEY가 비어 있으면 데모 모드가 됩니다.
"""
import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


class Config:
    DART_API_KEY = os.getenv("DART_API_KEY", "").strip()
    DATABASE_PATH = str(PROJECT_ROOT / os.getenv("DATABASE_PATH", "data/credit_ews.sqlite3"))
    DEMO_MODE = DART_API_KEY == ""

    # 캐시 유지 시간(초): 같은 데이터를 다시 요청하지 않도록 DB에 저장해 둔 값을 쓰는 기간
    CACHE_TTL_COMPANY = 7 * 24 * 3600      # 기업개황: 7일
    CACHE_TTL_FILINGS = 6 * 3600           # 공시 목록: 6시간
    CACHE_TTL_FINANCIALS = 30 * 24 * 3600  # 재무제표: 30일 (한 번 공시되면 거의 바뀌지 않음)
    CACHE_TTL_CORP_CODES = 24 * 3600       # 회사 고유번호 목록: 1일

    FINANCIAL_YEARS = 3  # 재무 분석에 쓰는 연도 수
