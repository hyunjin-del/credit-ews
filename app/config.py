"""설정 값을 한곳에 모아 둔 파일입니다.

.env 파일에 적은 값을 읽어 옵니다. DART_API_KEY가 비어 있으면 데모 모드가 됩니다.
"""
import hashlib
import os
import secrets
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


class Config:
    DART_API_KEY = os.getenv("DART_API_KEY", "").strip()
    # 공공데이터포털(data.go.kr) 일반 인증키(Decoding). 저축은행 건전성 지표(F8)에 쓰고, 국세청 키가 비어 있으면 그 대신으로도 씀
    DATA_GO_KR_KEY = os.getenv("DATA_GO_KR_KEY", "").strip()
    NTS_API_KEY = os.getenv("NTS_API_KEY", "").strip() or DATA_GO_KR_KEY  # 선택: 국세청 사업자 상태조회(휴업·폐업 경보)
    SITE_REPO_URL = os.getenv("SITE_REPO_URL", "").strip()  # 선택: 화면 아래에 보여 줄 GitHub 저장소 주소
    DEMO_MODE = DART_API_KEY == ""
    # 데모 모드와 실제 모드는 데이터베이스 파일을 따로 씁니다(가상 회사와 실제 회사가 섞이지 않게).
    DATABASE_PATH = str(PROJECT_ROOT / (
        "data/demo.sqlite3" if DEMO_MODE else os.getenv("DATABASE_PATH", "data/credit_ews.sqlite3")
    ))

    # 캐시 유지 시간(초): 같은 데이터를 다시 요청하지 않도록 DB에 저장해 둔 값을 쓰는 기간
    CACHE_TTL_COMPANY = 7 * 24 * 3600      # 기업개황: 7일
    CACHE_TTL_FILINGS = 6 * 3600           # 공시 목록: 6시간
    CACHE_TTL_FINANCIALS = 30 * 24 * 3600  # 재무제표: 30일 (한 번 공시되면 거의 바뀌지 않음)
    CACHE_TTL_CORP_CODES = 24 * 3600       # 회사 고유번호 목록: 1일
    CACHE_TTL_AUDIT = 30 * 24 * 3600       # 감사의견: 30일
    CACHE_TTL_BUSINESS = 24 * 3600         # 사업자 상태: 1일

    FINANCIAL_YEARS = 3  # 재무 분석에 쓰는 연도 수

    # ---------- 로그인 ----------
    # 허용할 계정 목록. 예) SITE_USERS=hyunjin:비밀번호1,friend:비밀번호2  (자세한 설명은 app/auth.py)
    SITE_USERS = os.getenv("SITE_USERS", "").strip()
    # Render 서버는 RENDER 환경변수를 스스로 넣어 줍니다. Render에서는 계정이 없어도 로그인 필수(닫힌 상태).
    ON_RENDER = bool(os.getenv("RENDER"))
    # 로그인 상태를 기억하는 쿠키를 서명하는 비밀 값. 따로 안 넣으면 계정·키 값으로 만들어 씁니다.
    SECRET_KEY = os.getenv("SECRET_KEY", "").strip() or (
        hashlib.sha256(f"credit-ews-session:{SITE_USERS}:{DART_API_KEY}".encode()).hexdigest()
        if SITE_USERS else secrets.token_hex(32)
    )
    # 가입 신청한 회원을 저장할 곳. 배포 사이트는 바깥 Postgres(Neon 등) 주소, 비우면 아래 SQLite 파일
    DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
    USERS_DB_PATH = str(PROJECT_ROOT / "data/users.sqlite3")
    # ---------- 기업리스크 보고서 ----------
    # Claude API 키(platform.claude.com). 비우면 보고서를 만들지 않습니다(저장된 보고서 보기는 가능).
    ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
    # 한 달 AI 비용 상한(달러). 넘으면 보고서 생성을 막습니다. 기본 $10(약 13,500원)
    AI_MONTHLY_BUDGET_USD = float(os.getenv("AI_MONTHLY_BUDGET_USD", "10") or 10)
    # 한국은행 ECOS 키(ecos.bok.or.kr, 무료). 비우면 거시경제 지표를 건너뜁니다.
    ECOS_API_KEY = os.getenv("ECOS_API_KEY", "").strip()
    # ---------- 관심기업 모니터링 ----------
    # 매일 아침 GitHub Actions가 /monitor/scheduled 를 부를 때 쓰는 비밀 토큰. 비우면 자동 점검 주소를 닫습니다.
    MONITOR_TOKEN = os.getenv("MONITOR_TOKEN", "").strip()
    PERMANENT_SESSION_LIFETIME = timedelta(hours=12)  # 12시간 지나면 다시 로그인
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = ON_RENDER  # Render(https)에서는 암호화된 연결로만 쿠키 전송
