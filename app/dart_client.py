"""DART 오픈API를 호출하는 파일입니다.

DART(금융감독원 전자공시시스템)는 회사 공시와 재무 데이터를 API로 제공합니다.
API 설명서: https://opendart.fss.or.kr/guide/main.do

이 파일은 "요청을 보내고 응답을 받아 오는 일"만 합니다.
받아 온 데이터를 저장하거나 계산하는 일은 service.py와 financials.py가 맡습니다.
"""
import io
import xml.etree.ElementTree as ET
import zipfile

import requests

BASE_URL = "https://opendart.fss.or.kr/api"
DART_VIEWER_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"

# DART가 돌려주는 상태 코드와 그 뜻 (DART 개발가이드 기준)
STATUS_MESSAGES = {
    "000": "정상",
    "010": "등록되지 않은 인증키입니다. .env의 DART_API_KEY를 확인하세요.",
    "011": "사용할 수 없는 인증키입니다.",
    "012": "접근할 수 없는 IP입니다.",
    "013": "조회된 데이터가 없습니다.",
    "014": "파일이 존재하지 않습니다.",
    "020": "오늘 요청 가능 횟수를 넘었습니다. 내일 다시 시도하세요.",
    "021": "조회 가능한 회사 개수를 넘었습니다.",
    "100": "요청 값이 올바르지 않습니다.",
    "101": "부적절한 접근입니다.",
    "800": "DART 시스템 점검 중입니다.",
    "900": "DART에서 정의되지 않은 오류가 났습니다.",
    "901": "개인정보 보유기간이 지난 인증키입니다. 키를 다시 발급받으세요.",
}

# 보고서 종류 코드
REPORT_CODES = {
    "annual": "11011",   # 사업보고서(연간)
    "half": "11012",     # 반기보고서
    "q1": "11013",       # 1분기보고서
    "q3": "11014",       # 3분기보고서
}


def network_message(exc: Exception) -> str:
    """연결 오류 안내. requests 오류 글에는 요청 주소(인증키 포함)가 들어 있어 그대로 보여 주면 안 됩니다."""
    kind = "응답 시간 초과" if isinstance(exc, requests.Timeout) else "연결 실패"
    return f"DART 서버에 연결하지 못했습니다({kind}). 잠시 뒤 다시 시도하세요."


class DartError(Exception):
    """DART가 오류 상태를 돌려줬을 때 쓰는 예외입니다."""

    def __init__(self, status: str, message: str | None = None):
        self.status = status
        super().__init__(message or STATUS_MESSAGES.get(status, f"알 수 없는 오류 (코드 {status})"))


class NoDataError(DartError):
    """상태 013: 조회된 데이터가 없음. 오류라기보다 '결과 없음'이라 따로 구분합니다."""


class DartClient:
    def __init__(self, api_key: str, timeout: float = 20.0, session: requests.Session | None = None):
        if not api_key:
            raise ValueError("DART_API_KEY가 비어 있습니다.")
        self.api_key = api_key
        self.timeout = timeout
        self.session = session or requests.Session()

    # ---------- 내부 공통 함수 ----------
    def _get_json(self, endpoint: str, **params) -> dict:
        params["crtfc_key"] = self.api_key
        try:
            response = self.session.get(f"{BASE_URL}/{endpoint}", params=params, timeout=self.timeout)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise DartError("network", network_message(exc)) from exc

        data = response.json()
        status = data.get("status", "900")
        if status == "013":
            raise NoDataError(status)
        if status != "000":
            raise DartError(status)
        return data

    # ---------- 1. 회사 고유번호 목록 ----------
    def download_corp_codes(self) -> list[dict]:
        """전체 회사의 고유번호 목록을 내려받습니다(ZIP 안의 XML).

        DART의 다른 API는 대부분 회사명이 아니라 8자리 고유번호(corp_code)로 회사를 구분합니다.
        """
        try:
            response = self.session.get(
                f"{BASE_URL}/corpCode.xml", params={"crtfc_key": self.api_key}, timeout=120
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            raise DartError("network", network_message(exc)) from exc

        # 키가 잘못되면 ZIP 대신 오류 XML/JSON이 옵니다.
        if not response.content.startswith(b"PK"):
            status = "900"
            try:
                root = ET.fromstring(response.content)
                status = root.findtext("status", "900")
            except ET.ParseError:
                pass
            raise DartError(status)
        return parse_corp_code_zip(response.content)

    # ---------- 2. 기업개황 ----------
    def get_company(self, corp_code: str) -> dict:
        """대표자, 업종, 결산월, 사업자등록번호 같은 기본 정보."""
        return self._get_json("company.json", corp_code=corp_code)

    # ---------- 3. 공시 목록 ----------
    def list_filings(self, corp_code: str, begin: str, end: str, max_pages: int = 5,
                     pblntf_ty: str | None = None) -> list[dict]:
        """기간(YYYYMMDD) 안의 공시 목록. 최신순으로 돌려줍니다. pblntf_ty로 종류를 좁힐 수 있습니다(F=외부감사관련)."""
        filings: list[dict] = []
        extra = {"pblntf_ty": pblntf_ty} if pblntf_ty else {}
        for page in range(1, max_pages + 1):
            try:
                data = self._get_json(
                    "list.json", corp_code=corp_code, bgn_de=begin, end_de=end,
                    page_no=page, page_count=100, **extra,
                )
            except NoDataError:
                break
            filings.extend(data.get("list", []))
            if page >= int(data.get("total_page", 1)):
                break
        return filings

    def list_all_filings_page(self, begin: str, end: str, pblntf_ty: str, page: int) -> dict:
        """회사를 정하지 않고 기간(최대 3개월) 안의 모든 공시를 한 쪽(100건)씩 받습니다. 백테스트용.
        돌려주는 값: {"list": [...], "total_page": n}"""
        try:
            return self._get_json("list.json", bgn_de=begin, end_de=end, pblntf_ty=pblntf_ty,
                                  page_no=page, page_count=100)
        except NoDataError:
            return {"list": [], "total_page": 0}

    # ---------- 4. 재무제표 ----------
    def get_financial_statements(self, corp_code: str, year: int, report: str = "annual", fs_div: str = "CFS") -> list[dict]:
        """단일회사 전체 재무제표.

        fs_div: "CFS" = 연결재무제표(자회사 포함 그룹 전체), "OFS" = 별도재무제표(회사 하나만)
        """
        data = self._get_json(
            "fnlttSinglAcntAll.json", corp_code=corp_code, bsns_year=str(year),
            reprt_code=REPORT_CODES[report], fs_div=fs_div,
        )
        return data.get("list", [])

    # ---------- 5. 감사의견 ----------
    def get_audit_opinion(self, corp_code: str, year: int, report: str = "annual") -> list[dict]:
        """회계감사인의 명칭과 감사의견(사업보고서 기준). 당기·전기 등 여러 행이 올 수 있습니다."""
        data = self._get_json(
            "accnutAdtorNmNdAdtOpinion.json", corp_code=corp_code, bsns_year=str(year),
            reprt_code=REPORT_CODES[report],
        )
        return data.get("list", [])


    # ---------- 6. 공시 원문 ----------
    def get_document(self, rcept_no: str) -> bytes:
        """공시 원문 파일(ZIP 안의 XML). 비상장사 감사보고서에서 재무제표를 옮겨 적을 때 씁니다."""
        try:
            response = self.session.get(f"{BASE_URL}/document.xml",
                                        params={"crtfc_key": self.api_key, "rcept_no": rcept_no}, timeout=60)
            response.raise_for_status()
        except requests.RequestException as exc:
            raise DartError("network", network_message(exc)) from exc
        if not response.content.startswith(b"PK"):
            status = "900"
            try:
                status = ET.fromstring(response.content).findtext("status", "900")
            except ET.ParseError:
                try:
                    status = response.json().get("status", "900")
                except ValueError:
                    pass
            if status == "013":
                raise NoDataError(status)
            raise DartError(status)
        return response.content

    # ---------- 7. 여러 회사의 주요 계정(동종업계 비교용) ----------
    def get_multi_accounts(self, corp_codes: list[str], year: int, report: str = "annual") -> list[dict]:
        """여러 회사(최대 100개)의 주요 계정(자산·부채·자본·매출·영업이익·순이익 등)을 한 번에 받습니다."""
        try:
            data = self._get_json("fnlttMultiAcnt.json", corp_code=",".join(corp_codes), bsns_year=str(year),
                                  reprt_code=REPORT_CODES[report])
        except NoDataError:
            return []
        return data.get("list", [])


def parse_corp_code_zip(content: bytes) -> list[dict]:
    """corpCode.xml ZIP 파일 내용을 회사 목록(dict 리스트)으로 바꿉니다."""
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        xml_name = next(name for name in zf.namelist() if name.lower().endswith(".xml"))
        root = ET.fromstring(zf.read(xml_name))

    corps = []
    for item in root.iter("list"):
        stock_code = (item.findtext("stock_code") or "").strip()
        corps.append({
            "corp_code": (item.findtext("corp_code") or "").strip(),
            "corp_name": (item.findtext("corp_name") or "").strip(),
            "stock_code": stock_code or None,
            "modify_date": (item.findtext("modify_date") or "").strip(),
        })
    return corps


def viewer_url(rcept_no: str) -> str:
    """공시 접수번호로 DART 원문 보기 주소를 만듭니다."""
    return DART_VIEWER_URL.format(rcept_no=rcept_no)
