"""화면에 필요한 데이터를 준비하는 파일입니다.

순서: DB 캐시 확인 → 없으면 DART에 요청 → 받은 값을 캐시에 저장 → 계산해서 화면으로 넘김.
데모 모드(API 키 없음)에서는 DART 대신 demo_data.py의 가상 회사 데이터를 씁니다.
"""
import re
import time
from datetime import date, timedelta

from . import demo_data
from .dart_client import DartClient, DartError, NoDataError, viewer_url
from .db import Database
from .early_warning import UNKNOWN, evaluate_rules, risk_grade
from .financials import YearFinancials, build_analysis, standardize
from .nts_client import NtsClient, NtsError

CORP_CLASS_LABELS = {"Y": "유가증권시장", "K": "코스닥", "N": "코넥스", "E": "기타(비상장 등)"}


class CompanyService:
    def __init__(self, config: dict, db: Database, client: DartClient | None = None, nts: NtsClient | None = None):
        self.config = config
        self.db = db
        self.demo = config["DEMO_MODE"]
        self.client = client if client is not None else (None if self.demo else DartClient(config["DART_API_KEY"]))
        nts_key = config.get("NTS_API_KEY", "")
        self.nts = nts if nts is not None else (NtsClient(nts_key) if nts_key and not self.demo else None)
        # 비상장사 감사보고서 추출 결과를 읽는 함수(unlisted.init_app이 채움). 없으면 비상장사 재무는 비어 있음.
        self.extracted = None
        self.savings = None  # 저축은행 건전성 지표(F8). savings.init_app()이 채움

    # ---------- 회사 고유번호 목록 ----------
    def ensure_corp_codes(self) -> None:
        """검색에 쓰는 회사 목록이 없거나 오래됐으면 DART에서 다시 받아 옵니다."""
        if self.demo:
            if self.db.count_corps() == 0:
                self.db.replace_corps(demo_data.CORPS)
            return
        updated = self.db.corps_updated_at()
        has_demo_corps = self.db.get_corp(demo_data.CORPS[0]["corp_code"]) is not None  # 데모 목록이 남아 있으면 교체
        if (self.db.count_corps() == 0 or updated is None or has_demo_corps
                or time.time() - updated > self.config["CACHE_TTL_CORP_CODES"]):
            self.db.replace_corps(self.client.download_corp_codes())

    def search(self, query: str) -> list[dict]:
        if not query.strip():
            return []
        self.ensure_corp_codes()
        return self.db.search_corps(query)

    # ---------- 기업개황 ----------
    def company(self, corp_code: str) -> dict:
        if self.demo:
            info = demo_data.COMPANIES.get(corp_code)
            if info is None:
                raise NoDataError("013")
            return dict(info)
        key = f"company:{corp_code}"
        cached = self.db.cache_get(key, self.config["CACHE_TTL_COMPANY"])
        if cached is not None:
            return cached
        info = self.client.get_company(corp_code)
        self.db.cache_set(key, info)
        return info

    # ---------- 공시 목록 (최근 12개월) ----------
    def filings(self, corp_code: str, today: date | None = None) -> list[dict]:
        today = today or date.today()
        if self.demo:
            rows = demo_data.FILINGS.get(corp_code, [])
        else:
            key = f"filings:{corp_code}:{today.isoformat()}"
            rows = self.db.cache_get(key, self.config["CACHE_TTL_FILINGS"])
            if rows is None:
                begin = (today - timedelta(days=365)).strftime("%Y%m%d")
                rows = self.client.list_filings(corp_code, begin, today.strftime("%Y%m%d"))
                self.db.cache_set(key, rows)
        rows = sorted(rows, key=lambda r: (r["rcept_dt"], r["rcept_no"]), reverse=True)  # 최신순
        return [
            {
                "date": f"{r['rcept_dt'][:4]}-{r['rcept_dt'][4:6]}-{r['rcept_dt'][6:8]}",
                "title": r["report_nm"].strip(),
                "filer": r.get("flr_nm", ""),
                "url": viewer_url(r["rcept_no"]) if not self.demo else None,
                "rcept_no": r["rcept_no"],
            }
            for r in rows
        ]

    # ---------- 재무제표 (최근 3개년) ----------
    def _year_statements(self, corp_code: str, year: int) -> YearFinancials | None:
        """한 해의 사업보고서 재무제표. 연결(CFS)을 먼저 찾고 없으면 별도(OFS)를 씁니다."""
        if self.demo:
            data = demo_data.FINANCIALS.get(corp_code, {}).get(year)
            return standardize(data, year, "CFS") if data else None

        for fs_div in ("CFS", "OFS"):
            key = f"fs:{corp_code}:{year}:annual:{fs_div}"
            rows = self.db.cache_get(key, self.config["CACHE_TTL_FINANCIALS"])
            if rows is None:
                try:
                    rows = self.client.get_financial_statements(corp_code, year, "annual", fs_div)
                except NoDataError:
                    rows = []
                self.db.cache_set(key, rows)  # "없음"도 저장해서 같은 요청을 반복하지 않음
            if rows:
                return standardize(rows, year, fs_div)
        return None

    def financial_analysis(self, corp_code: str, today: date | None = None) -> list[dict]:
        """가장 최근 사업보고서 연도부터 거꾸로 찾아 최대 3개년을 분석합니다.

        사업보고서는 결산 후 90일 안에 나오므로, 올해 초에는 작년 보고서가 아직 없을 수 있습니다.
        그래서 작년부터 시작해 데이터가 있는 해를 찾습니다.
        """
        today = today or date.today()
        wanted = self.config["FINANCIAL_YEARS"]
        found: list[YearFinancials] = []
        year = today.year - 1
        # 비교용(매출 증가율)으로 한 해 더 가져옵니다.
        while len(found) < wanted + 1 and year >= today.year - 1 - (wanted + 2):
            yf = self._year_statements(corp_code, year)
            if yf is not None:
                found.append(yf)
            elif not found and year < today.year - 2:
                break  # 최근 2년 모두 없으면 재무제표를 내지 않는 회사로 봅니다
            year -= 1
        analysis = build_analysis(found)
        return analysis[-wanted:]  # 비교용으로 가져온 가장 오래된 해는 표에서 뺍니다

    # ---------- 감사의견 (사업보고서 기준) ----------
    def audit_opinion(self, corp_code: str, year: int | None) -> tuple[list[dict] | None, str]:
        """(감사의견 행 목록, 찾지 못한 이유)를 돌려줍니다.

        최근 사업보고서 연도에 자료가 없으면 전년도를 한 번 더 찾습니다.
        자료가 없다는 결과는 저장하지 않습니다(나중에 DART에 올라오면 바로 반영되도록).
        """
        if self.demo:
            rows = demo_data.AUDIT.get(corp_code)
            return rows, "" if rows else "데모 데이터 없음"
        if year is None:
            return None, "재무제표가 없어 사업보고서 연도를 알 수 없음"
        reasons = []
        for y in (year, year - 1):
            key = f"audit:{corp_code}:{y}"
            rows = self.db.cache_get(key, self.config["CACHE_TTL_AUDIT"])
            if rows:
                return rows, ""
            try:
                rows = self.client.get_audit_opinion(corp_code, y)
            except NoDataError:
                reasons.append(f"{y}년: DART 자료 없음(013)")
                continue
            except DartError as exc:
                reasons.append(f"{y}년: {exc}")
                continue
            if rows:
                self.db.cache_set(key, rows)
                return rows, ""
            reasons.append(f"{y}년: 응답은 왔지만 목록이 비어 있음")
        return None, "감사의견을 찾지 못함 — " + "; ".join(reasons)

    # ---------- 감사보고서 목록 (비상장사, F7) ----------
    def audit_report_filings(self, corp_code: str, today: date | None = None) -> list[dict]:
        """최근 3년 감사보고서(연결 제외) 목록, 최신 사업연도부터. 같은 연도에 정정이 있으면 가장 최근 것.
        [{rcept_no, title, date, auditor, fiscal_year, url}]"""
        if self.demo:
            return []
        today = today or date.today()
        key = f"auditfilings:{corp_code}:{today.isoformat()}"
        cached = self.db.cache_get(key, 24 * 3600)
        if cached is not None:
            return cached
        try:
            rows = self.client.list_filings(corp_code, (today - timedelta(days=3 * 365 + 60)).strftime("%Y%m%d"),
                                            today.strftime("%Y%m%d"), max_pages=3, pblntf_ty="F")
        except NoDataError:
            rows = []
        by_year: dict[int, dict] = {}
        for row in rows:
            title = (row.get("report_nm") or "").strip()
            plain = title.replace(" ", "")
            m = re.search(r"\((\d{4})\.(\d{2})\)", plain)
            if "감사보고서" not in plain or "연결" in plain or not m:
                continue
            year = int(m.group(1))
            item = {"rcept_no": row.get("rcept_no"), "title": title, "date": row.get("rcept_dt", ""),
                    "auditor": (row.get("flr_nm") or "").strip(), "fiscal_year": year,
                    "url": viewer_url(row.get("rcept_no", ""))}
            if year not in by_year or item["date"] > by_year[year]["date"]:
                by_year[year] = item
        result = [by_year[y] for y in sorted(by_year, reverse=True)]
        self.db.cache_set(key, result)
        return result

    # ---------- 사업자 상태 (국세청, 선택) ----------
    def business_status(self, bizr_no: str | None) -> tuple[dict | None, str]:
        """(상태, 확인하지 못한 이유)를 돌려줍니다."""
        if self.demo:
            return demo_data.BUSINESS_STATUS.get(bizr_no or ""), "데모 데이터 없음"
        if self.nts is None:
            return None, "국세청 API 키 없음(.env의 DATA_GO_KR_KEY 또는 NTS_API_KEY)"
        if not bizr_no:
            return None, "사업자등록번호 정보 없음"
        key = f"nts:{bizr_no}"
        status = self.db.cache_get(key, self.config["CACHE_TTL_BUSINESS"])
        if status is None:
            try:
                status = self.nts.business_status(bizr_no)
            except NtsError as exc:
                return None, str(exc)
            self.db.cache_set(key, status)
        return status, ""

    # ---------- 상세 화면용 묶음 ----------
    def company_overview(self, corp_code: str, today: date | None = None) -> dict:
        today = today or date.today()
        info = self.company(corp_code)
        errors = []
        try:
            filings = self.filings(corp_code, today)
        except DartError as exc:
            filings, errors = [], errors + [f"공시 목록: {exc}"]
        from .savings import is_financial
        if is_financial(info):
            return self._financial_overview(info, filings, errors, today)
        try:
            analysis = self.financial_analysis(corp_code, today)
        except DartError as exc:
            analysis, errors = [], errors + [f"재무제표: {exc}"]
        records = []
        if not analysis and info.get("corp_cls") not in ("Y", "K", "N") and self.extracted and not self.demo:
            records = self.extracted(corp_code)  # 비상장사: 감사보고서에서 추출해 둔 재무(F7)
        if records:
            from .unlisted import analysis_from_records, audit_rows_from_records
            analysis = analysis_from_records(records, self.config["FINANCIAL_YEARS"])
            audit_rows = audit_rows_from_records(records)
            audit_reason = "감사보고서 추출에서 감사의견을 확인하지 못함"
        else:
            audit_rows, audit_reason = self.audit_opinion(corp_code, analysis[-1]["year"] if analysis else None)
        biz_status, biz_reason = self.business_status(info.get("bizr_no"))

        rules = evaluate_rules(analysis, filings, audit_rows, info, biz_status, today, biz_reason, audit_reason)
        if records:
            for r in rules:
                if r.rule_id == "R6" and audit_rows:
                    r.evidence = [{"label": f"{rec['title']} 원문(DART, 감사보고서에서 추출)", "url": viewer_url(rec["rcept_no"]),
                                   "rcept_no": rec["rcept_no"]} for rec in records[:1]]
        return {
            "fs_source": "audit_report" if records else ("dart_api" if analysis else None),
            "extractions": records,
            "info": info,
            "market": CORP_CLASS_LABELS.get(info.get("corp_cls", ""), "—"),
            "filings": filings,
            "analysis": analysis,
            "rules": rules,
            "grade": risk_grade(rules, analysis),
            "errors": errors,
            "financial": None,
        }

    def _financial_overview(self, info: dict, filings: list[dict], errors: list[str], today: date) -> dict:
        """금융회사(F8): 일반 재무 규칙(R1~R5)·Altman Z''를 빼고, 저축은행은 건전성 지표(S1~S5)로 판정."""
        from .savings import EXCLUDED_GRADE, is_savings_bank
        corp_code = info["corp_code"]
        audit_rows, audit_reason = self.audit_opinion(corp_code, today.year - 1)
        biz_status, biz_reason = self.business_status(info.get("bizr_no"))
        disclosure = [r for r in evaluate_rules([], filings, audit_rows, info, biz_status, today, biz_reason, audit_reason)
                      if r.category != "재무"]
        financial = {"kind": "other", "view": None}
        if is_savings_bank(info) and self.savings is not None:
            s_rules, view = self.savings.evaluate(info, today)
            rules = s_rules + disclosure
            grade = risk_grade(rules, [])
            grade.update(model="savings", z_zone="해당 없음")
            financial = {"kind": "savings", "view": view}
        elif any(r.immediate_danger for r in disclosure):  # 회사 자신의 부도·회생 공시는 금융회사도 '위험'
            rules, grade = disclosure, risk_grade(disclosure, [])
            grade.update(z_zone="해당 없음")
        else:
            rules = disclosure
            grade = dict(EXCLUDED_GRADE)
            alerts = sorted((r for r in rules if r.points), key=lambda r: -r.points)
            grade.update(reasons=[f"[{r.category}] {r.title}: {r.detail}" for r in alerts][:3],
                         checked=sum(1 for r in rules if r.status != UNKNOWN), total_rules=len(rules))
        return {
            "fs_source": None,
            "extractions": [],
            "info": info,
            "market": CORP_CLASS_LABELS.get(info.get("corp_cls", ""), "—"),
            "filings": filings,
            "analysis": [],
            "rules": rules,
            "grade": grade,
            "errors": errors,
            "financial": financial,
        }
