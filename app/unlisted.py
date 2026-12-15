"""비상장사 재무 추출(F7): 사업보고서를 내지 않는 외부감사 대상 비상장사는 DART 재무 API에 숫자가 없습니다.
그래서 DART에 올라온 '감사보고서' 원문에서 Claude가 재무제표 숫자를 옮겨 적고, 코드가 채점합니다.

순서
1) DART 공시 목록에서 최근 감사보고서(연결 제외) 2건을 찾습니다(최근 2건 = 3개 사업연도).
2) DART 원문(document.xml, ZIP)을 받아 글자로 바꾸고, 감사인의 보고서와 재무제표 부분만 잘라냅니다(주석은 뺌).
3) Claude는 숫자를 '원문에 적힌 그대로' 옮겨 적기만 합니다(계산 금지).
4) 코드가 채점합니다.
   - 옮겨 적은 숫자가 원문에 정말 있는가(없으면 그 항목을 비움)
   - 자산총계 = 부채총계 + 자본총계 인가(안 맞으면 그해 재무상태표 숫자를 모두 비움)
   - 유동자산 ≤ 자산총계, 유동부채 ≤ 부채총계 인가
   - 계속기업·강조사항 인용문이 원문에 글자 그대로 있는가
5) 채점을 통과한 숫자만 저장하고, 기업 화면의 재무 분석·조기경보·위험 등급에 씁니다("감사보고서에서 추출" 표시).

추출은 돈이 드는 작업(Claude)이라 관리자만 실행하고, 결과는 DB(Neon)에 영구 저장합니다(감사보고서는 바뀌지 않음).
"""
import html
import io
import json
import logging
import re
import threading
import time
import uuid
import zipfile
from html.parser import HTMLParser

from flask import Blueprint, abort, current_app, flash, redirect, render_template, url_for

from . import risk_report as rr
from .auth import current_user
from .dart_client import DartError, viewer_url
from .financials import YearFinancials, build_analysis
from .user_store import UserStore, UserStoreError, now_text

log = logging.getLogger(__name__)

MODEL = "claude-sonnet-5-5"   # 숫자 옮겨 적기는 Sonnet으로 충분하고, 코드 채점이 정확도를 지킵니다
EFFORT = "medium"
MAX_TOKENS = 6000
MAX_CHARS = 60_000            # Claude에 보내는 원문 길이 상한(약 3만 토큰)
REPORTS_TO_EXTRACT = 2        # 최근 감사보고서 2건 = 3개 사업연도
EST_COST_PER_REPORT = 0.12    # 화면에 보여 줄 대략적인 비용(달러)
RUNNING, DONE, FAILED = "running", "done", "failed"
STALE_SECONDS = 20 * 60
UNITS = {"원": 1, "천원": 1_000, "백만원": 1_000_000}
FS_DIV = "AUDIT"              # financials.YearFinancials.fs_div 값: '감사보고서에서 추출'

ITEMS = {  # 키: 화면 이름 (financials.ACCOUNT_MAP과 같은 키)
    "revenue": "매출액(영업수익)",
    "operating_income": "영업이익(손실)",
    "net_income": "당기순이익(손실)",
    "interest_expense": "이자비용",
    "finance_costs": "금융비용(금융원가)",
    "total_assets": "자산총계",
    "total_liabilities": "부채총계",
    "total_equity": "자본총계",
    "current_assets": "유동자산",
    "current_liabilities": "유동부채",
    "issued_capital": "자본금",
    "retained_earnings": "이익잉여금(결손금)",
    "operating_cash_flow": "영업활동현금흐름",
}
BS_KEYS = ("total_assets", "total_liabilities", "total_equity", "current_assets", "current_liabilities",
           "issued_capital", "retained_earnings")

SCHEMA_TABLE = [
    """CREATE TABLE IF NOT EXISTS fs_extractions (
        id            TEXT PRIMARY KEY,
        corp_code     TEXT NOT NULL,
        corp_name     TEXT NOT NULL,
        rcept_no      TEXT NOT NULL,
        title         TEXT NOT NULL,
        fiscal_year   INTEGER NOT NULL,
        auditor       TEXT,
        status        TEXT NOT NULL,
        model         TEXT NOT NULL,
        data_json     TEXT,
        checks_json   TEXT,
        cost_usd      DOUBLE PRECISION NOT NULL DEFAULT 0,
        error         TEXT,
        created_by    TEXT,
        created_at    TEXT NOT NULL,
        started_epoch DOUBLE PRECISION NOT NULL
    )""",
]


# ---------------------------------------------------------------- 1) 원문 → 글자
class _TextParser(HTMLParser):
    """DART 원문(XML/HTML 비슷한 형식)을 글자로 바꿉니다. 표는 줄마다 '칸 | 칸' 형태로 남깁니다."""
    BREAK = {"p", "br", "title", "tr", "table", "div", "section-1", "section-2", "section-3", "cover-title", "li"}
    CELL = {"td", "th", "te", "tu"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BREAK:
            self.parts.append("\n")
        elif tag in self.CELL:
            self.parts.append(" | ")

    def handle_endtag(self, tag):
        if tag in self.BREAK:
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def _decode(raw: bytes) -> str:
    for enc in ("utf-8", "cp949"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def doc_to_text(content: bytes) -> str:
    """document.xml ZIP(또는 XML 하나) → 글자. 본문 파일(이름이 가장 짧은 것)을 먼저 둡니다."""
    if content.startswith(b"PK"):
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            names = sorted(zf.namelist(), key=lambda n: (len(n), n))
            raws = [zf.read(n) for n in names if n.lower().endswith((".xml", ".htm", ".html"))]
    else:
        raws = [content]
    texts = []
    for raw in raws:
        parser = _TextParser()
        parser.feed(_decode(raw))
        texts.append("".join(parser.parts))
    text = html.unescape("\n".join(texts)).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip(" |") for line in text.splitlines()]
    return "\n".join(line for line in lines if line.strip())


_STATEMENT = re.compile(r"재\s*무\s*상\s*태\s*표|대\s*차\s*대\s*조\s*표")
_CASHFLOW = re.compile(r"현\s*금\s*흐\s*름\s*표")
_NOTES = re.compile(r"^\s*(?:\d+\.\s*)?(?:재무제표에\s*대한\s*)?주\s*석\s*$|^\s*주석\s*\(", re.M)


def trim_for_statements(text: str) -> str:
    """감사인의 보고서(앞부분) + 재무제표 본문만 남기고 주석은 뺍니다. 너무 길면 자릅니다."""
    first = _STATEMENT.search(text)
    if not first:
        return text[:MAX_CHARS]
    head = text[:first.start()]
    if len(head) > 15_000:          # 감사인의 보고서가 아주 길면 앞부분만
        head = head[:15_000]
    body = text[first.start():]
    cash = _CASHFLOW.search(body)
    notes = _NOTES.search(body, cash.end() if cash else 0)
    if notes:
        body = body[:notes.start()]
    return (head + "\n" + body)[:MAX_CHARS]


# ---------------------------------------------------------------- 2) Claude에게 옮겨 적기 맡기기
EXTRACT_SYSTEM = """너는 회계 감사보고서에서 숫자를 옮겨 적는 사람이다.
규칙:
- 재무상태표·손익계산서(포괄손익계산서)·현금흐름표에 적힌 금액을 '원문에 적힌 글자 그대로' 옮긴다. 쉼표·괄호·마이너스 표시도 그대로.
- 계산하거나 단위를 바꾸지 않는다. 여러 줄을 더하지 않는다(차입금은 줄마다 따로 적는다).
- 원문에 그 항목이 없으면 null. 비슷한 이름이면 가장 가까운 항목 하나만 쓴다(예: 매출액이 없고 영업수익이 있으면 영업수익).
- 당기와 전기 두 기간을 모두 적는다. label은 '당기' 또는 '전기'.
- unit은 표 위의 '(단위: …)'를 보고 원·천원·백만원 중 하나. 모르면 '확인불가'.
- 감사의견은 감사인의 보고서 첫 부분을 보고 적정·한정·부적정·의견거절 중 하나.
- going_concern_quote: '계속기업 관련 중요한 불확실성' 같은 문단이 있으면 그 문장 하나를 원문 그대로. 없으면 null.
- emphasis_quote: '강조사항' 문단이 있으면 그 문장 하나를 원문 그대로. 없으면 null."""

_AMOUNT = {"type": ["string", "null"]}
EXTRACT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["unit", "statement_type", "periods", "audit"],
    "properties": {
        "unit": {"type": "string", "enum": ["원", "천원", "백만원", "확인불가"]},
        "statement_type": {"type": "string", "enum": ["별도", "연결", "확인불가"]},
        "periods": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["label", "items", "borrowings"],
                "properties": {
                    "label": {"type": "string", "enum": ["당기", "전기"]},
                    "items": {"type": "object", "additionalProperties": False, "required": list(ITEMS),
                              "properties": {k: _AMOUNT for k in ITEMS}},
                    "borrowings": {
                        "type": "array",
                        "items": {"type": "object", "additionalProperties": False, "required": ["name", "amount"],
                                  "properties": {"name": {"type": "string"}, "amount": {"type": "string"}}},
                    },
                },
            },
        },
        "audit": {
            "type": "object",
            "additionalProperties": False,
            "required": ["opinion", "going_concern_quote", "emphasis_quote"],
            "properties": {
                "opinion": {"type": "string", "enum": ["적정", "한정", "부적정", "의견거절", "확인불가"]},
                "going_concern_quote": {"type": ["string", "null"]},
                "emphasis_quote": {"type": ["string", "null"]},
            },
        },
    },
}


def extract_user_prompt(corp_name: str, title: str, text: str) -> str:
    items = "\n".join(f"- {k}: {v}" for k, v in ITEMS.items())
    return (f"회사: {corp_name}\n보고서: {title}\n\n옮겨 적을 항목(키: 이름):\n{items}\n"
            f"- borrowings: 재무상태표의 차입금 계정(단기차입금, 장기차입금, 유동성장기부채, 사채 등) 줄마다\n\n"
            f"<원문>\n{text}\n</원문>")


# ---------------------------------------------------------------- 3) 코드 채점
_NUM = re.compile(r"[(\-△▲]?\s*\d{1,3}(?:,\d{3})+(?:\.\d+)?\s*\)?|[(\-△▲]?\s*\d+(?:\.\d+)?\s*\)?")


def parse_written(value: str | None) -> float | None:
    """원문 표기('1,234', '(1,234)', '△1,234', '-1,234')를 숫자로. 못 읽으면 None."""
    if value is None:
        return None
    text = str(value).strip().replace(" ", "")
    if text in ("", "-", "—"):
        return None
    negative = text.startswith(("(", "-", "△", "▲")) or text.endswith(")")
    digits = re.sub(r"[^\d.]", "", text)
    if not digits or digits == ".":
        return None
    try:
        number = float(digits)
    except ValueError:
        return None
    return -number if negative else number


def numbers_in(text: str) -> set[float]:
    """원문에 나오는 모든 숫자(부호 없이)."""
    found = set()
    for m in _NUM.finditer(text):
        v = parse_written(m.group(0))
        if v is not None:
            found.add(abs(v))
    return found


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def verify(extracted: dict, source: str, fiscal_year: int) -> tuple[list[dict], dict, dict]:
    """채점. (해마다 통과한 숫자[{year, items, notes}], 감사의견, 채점 기록)을 돌려줍니다."""
    pool = numbers_in(source)
    squashed = _squash(source)
    unit = extracted.get("unit")
    checks = {"unit": unit, "items_total": 0, "items_verified": 0, "dropped": [], "identity": [], "quotes": []}
    if unit not in UNITS:
        checks["fatal"] = "표의 금액 단위를 확인하지 못해 숫자를 쓰지 않음"
        return [], {}, checks
    mult = UNITS[unit]
    if not re.search(rf"단위\s*[:：]?\s*{unit}", source):
        checks["unit_warning"] = f"원문에서 '단위: {unit}' 표기를 찾지 못함(다른 표기일 수 있음)"

    years = []
    for period in extracted.get("periods", []):
        year = fiscal_year if period.get("label") == "당기" else fiscal_year - 1
        items, notes = {}, []
        for key, written in (period.get("items") or {}).items():
            if key not in ITEMS or written is None:
                continue
            checks["items_total"] += 1
            value = parse_written(written)
            if value is None or abs(value) not in pool:
                checks["dropped"].append(f"{year}년 {ITEMS[key]} '{written}' — 원문에서 찾지 못함")
                continue
            checks["items_verified"] += 1
            items[key] = value * mult
        total, found = 0.0, False
        for row in period.get("borrowings") or []:
            checks["items_total"] += 1
            value = parse_written(row.get("amount"))
            if value is None or abs(value) not in pool:
                checks["dropped"].append(f"{year}년 차입금 '{row.get('name')}' '{row.get('amount')}' — 원문에서 찾지 못함")
                continue
            checks["items_verified"] += 1
            total, found = total + abs(value) * mult, True
        items["borrowings"] = total if found else None
        if not found:
            notes.append("차입금 계정을 찾지 못함(차입금의존도 계산 불가)")

        # 재무상태표 등식: 자산총계 = 부채총계 + 자본총계 (단위 반올림 차이만 허용)
        a, liab, eq = items.get("total_assets"), items.get("total_liabilities"), items.get("total_equity")
        if None not in (a, liab, eq):
            gap = abs(a - (liab + eq))
            ok = gap <= max(3 * mult, abs(a) * 0.0005)
            checks["identity"].append({"year": year, "ok": ok,
                                       "text": f"{year}년 자산총계 = 부채총계 + 자본총계 → {'맞음' if ok else '안 맞음'}"})
            if not ok:
                for key in BS_KEYS:
                    items.pop(key, None)
                notes.append("재무상태표 합계가 맞지 않아 그해 재무상태표 숫자를 쓰지 않음")
        else:
            checks["identity"].append({"year": year, "ok": False,
                                       "text": f"{year}년 자산·부채·자본총계 중 일부가 없어 합계 검사를 못 함"})
        for small, big, label in (("current_assets", "total_assets", "유동자산 ≤ 자산총계"),
                                  ("current_liabilities", "total_liabilities", "유동부채 ≤ 부채총계")):
            if items.get(small) is not None and items.get(big) is not None and abs(items[small]) > abs(items[big]) * 1.0005:
                items.pop(small)
                notes.append(f"{label}이 맞지 않아 {ITEMS[small]}을 쓰지 않음")
        if items.get("interest_expense") is None and items.get("finance_costs") is not None:
            items["interest_expense"] = items["finance_costs"]
            notes.append("이자비용 대신 금융비용을 사용함(이자 외 비용 포함, 이자보상배율이 낮게 나올 수 있음)")
        for key in ITEMS:
            items.setdefault(key, None)
        notes.insert(0, "감사보고서 원문에서 추출(숫자마다 원문 대조, 합계 검사 통과분만 사용)")
        years.append({"year": year, "items": items, "notes": notes})

    audit = dict(extracted.get("audit") or {})
    for key, label in (("going_concern_quote", "계속기업 불확실성 문장"), ("emphasis_quote", "강조사항 문장")):
        quote = audit.get(key)
        if quote:
            ok = _squash(quote) in squashed
            checks["quotes"].append({"label": label, "ok": ok, "text": quote[:200]})
            if not ok:
                audit[key] = None
    infer_debt_free(years, checks)
    return years, audit, checks


NO_BORROWING_NOTE = "재무상태표에 차입금 계정이 없음 → 차입금 0(무차입)으로 봄"
NO_INTEREST_NOTE = "손익계산서에 이자비용·금융비용이 없고 차입금도 없음 → 이자 부담 없음으로 봄"


def infer_debt_free(years: list[dict], checks: dict) -> None:
    """'못 찾음'과 '원래 없음'을 구분합니다(2026-12-15, 아성다이소 시험 결과).

    Claude가 차입금 줄을 하나도 적지 않았고(버린 차입금 줄도 없음) 그해 재무상태표 합계 검사가 맞았다면
    차입금이 없는 회사로 보고 0으로 둡니다. 그때 손익계산서에 이자비용·금융비용도 없으면 이자비용 0.
    차입금 줄을 적었는데 원문 대조에서 버렸다면 '못 찾음'(None) 그대로 둡니다.
    """
    dropped = checks.get("dropped") or []
    ok_years = {c["year"] for c in checks.get("identity") or [] if c.get("ok")}
    for y in years:
        items, notes, year = y["items"], y["notes"], y["year"]
        if items.get("borrowings") is None and year in ok_years and items.get("total_liabilities") is not None \
                and not any(d.startswith(f"{year}년 차입금") for d in dropped):
            items["borrowings"] = 0.0
            y["notes"] = notes = [n for n in notes if not n.startswith("차입금 계정을 찾지 못함")] + [NO_BORROWING_NOTE]
        if items.get("borrowings") == 0 and items.get("interest_expense") is None and items.get("finance_costs") is None:
            items["interest_expense"] = 0.0
            if NO_INTEREST_NOTE not in notes:
                notes.append(NO_INTEREST_NOTE)


# ---------------------------------------------------------------- 4) 저장된 추출 → 재무 분석·감사의견
def analysis_from_records(records: list[dict], wanted: int = 3) -> list[dict]:
    """최근 보고서의 숫자를 우선으로 해마다 하나씩 모아 재무 분석 형식으로 만듭니다."""
    by_year: dict[int, dict] = {}
    for rec in sorted(records, key=lambda r: r["fiscal_year"], reverse=True):
        years = [{"year": y["year"], "items": dict(y["items"]), "notes": list(y["notes"])}
                 for y in (rec.get("data") or {}).get("years", [])]
        infer_debt_free(years, rec.get("checks") or {})  # 예전에 저장한 추출 결과에도 같은 판단을 적용
        for y in years:
            by_year.setdefault(y["year"], y)
    years = [YearFinancials(year=y["year"], fs_div=FS_DIV, items=dict(y["items"]), notes=list(y["notes"]))
             for y in by_year.values()]
    return build_analysis(years)[-wanted:]


def audit_rows_from_records(records: list[dict]) -> list[dict] | None:
    """조기경보 R6이 읽는 형식(사업보고서 감사의견 API와 같은 모양)으로 바꿉니다."""
    recs = sorted(records, key=lambda r: r["fiscal_year"], reverse=True)
    if not recs:
        return None
    latest = recs[0]
    audit = (latest.get("data") or {}).get("audit") or {}
    if audit.get("opinion") in (None, "확인불가"):
        return None
    matters = " ".join(filter(None, (
        f"계속기업 관련 중요한 불확실성: {audit['going_concern_quote']}" if audit.get("going_concern_quote") else None,
        f"강조사항: {audit['emphasis_quote']}" if audit.get("emphasis_quote") else None)))
    rows = [{"bsns_year": "당기", "adtor": latest.get("auditor") or "", "adt_opinion": audit["opinion"],
             "emphs_matter": matters or "-"}]
    for rec in recs[1:2]:  # 전년 감사인(감사인 교체 확인용)
        rows.append({"bsns_year": "전기", "adtor": rec.get("auditor") or "", "adt_opinion": "", "emphs_matter": "-"})
    return rows


# ---------------------------------------------------------------- 5) 저장소
class ExtractionStore:
    def __init__(self, user_store: UserStore, clock=time.time):
        self.users = user_store
        self.clock = clock
        self._ready = False

    def _run(self, sql, params=()):
        if not self._ready:
            for statement in SCHEMA_TABLE:
                self.users._run(statement)
            self._ready = True
        return self.users._run(sql, params)

    @staticmethod
    def _load(row: dict) -> dict:
        row = dict(row)
        row["data"] = json.loads(row.pop("data_json") or "null")
        row["checks"] = json.loads(row.pop("checks_json") or "null")
        return row

    def start(self, corp_code, corp_name, filing: dict, created_by: str) -> str:
        rid = uuid.uuid4().hex
        self._run("INSERT INTO fs_extractions (id, corp_code, corp_name, rcept_no, title, fiscal_year, auditor, status, "
                  "model, created_by, created_at, started_epoch) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                  (rid, corp_code, corp_name, filing["rcept_no"], filing["title"], filing["fiscal_year"],
                   filing.get("auditor"), RUNNING, MODEL, created_by, now_text(), self.clock()))
        return rid

    def finish(self, rid: str, data: dict, checks: dict, cost: float) -> None:
        self._run("UPDATE fs_extractions SET status = %s, data_json = %s, checks_json = %s, cost_usd = %s WHERE id = %s",
                  (DONE, json.dumps(data, ensure_ascii=False), json.dumps(checks, ensure_ascii=False), cost, rid))

    def fail(self, rid: str, error: str, cost: float = 0.0, checks: dict | None = None) -> None:
        self._run("UPDATE fs_extractions SET status = %s, error = %s, cost_usd = %s, checks_json = %s WHERE id = %s",
                  (FAILED, error[:500], cost, json.dumps(checks, ensure_ascii=False) if checks else None, rid))

    def _expire_stale(self) -> None:
        self._run("UPDATE fs_extractions SET status = %s, error = %s WHERE status = %s AND started_epoch < %s",
                  (FAILED, "서버가 다시 시작되어 중단됨", RUNNING, self.clock() - STALE_SECONDS))

    def for_corp(self, corp_code: str) -> list[dict]:
        self._expire_stale()
        rows, _ = self._run("SELECT * FROM fs_extractions WHERE corp_code = %s ORDER BY started_epoch DESC", (corp_code,))
        return [self._load(r) for r in rows]

    def done_for(self, corp_code: str) -> list[dict]:
        """보고서(접수번호)마다 가장 최근의 성공한 추출 하나씩, 최신 사업연도부터."""
        seen, out = set(), []
        for r in self.for_corp(corp_code):
            if r["status"] == DONE and r["rcept_no"] not in seen and (r.get("data") or {}).get("years"):
                seen.add(r["rcept_no"])
                out.append(r)
        return sorted(out, key=lambda r: r["fiscal_year"], reverse=True)

    def running(self, corp_code: str) -> bool:
        return any(r["status"] == RUNNING for r in self.for_corp(corp_code))

    def month_cost(self, ym: str) -> float:
        rows, _ = self._run("SELECT cost_usd, created_at FROM fs_extractions")
        return float(sum(float(r["cost_usd"] or 0) for r in rows if str(r["created_at"]).startswith(ym)))


# ---------------------------------------------------------------- 6) 실행
def extract_one(service, client, store: ExtractionStore, rid: str, corp_name: str, filing: dict) -> None:
    usage = {"input_tokens": 0, "output_tokens": 0}
    try:
        text = trim_for_statements(doc_to_text(service.client.get_document(filing["rcept_no"])))
        if not _STATEMENT.search(text):
            store.fail(rid, "원문에서 재무상태표를 찾지 못함(감사보고서 형식이 다르거나 첨부 파일에만 있음)")
            return
        extracted, usage = client.create_json(model=MODEL, system=EXTRACT_SYSTEM,
                                              user=extract_user_prompt(corp_name, filing["title"], text),
                                              schema=EXTRACT_SCHEMA, max_tokens=MAX_TOKENS, effort=EFFORT)
        cost = rr.cost_usd(MODEL, usage)
        years, audit, checks = verify(extracted, text, filing["fiscal_year"])
        checks["source_chars"] = len(text)
        if not years or not any(any(v is not None for v in y["items"].values()) for y in years):
            store.fail(rid, checks.get("fatal") or "채점을 통과한 숫자가 없음", cost, checks)
            return
        store.finish(rid, {"years": years, "audit": audit, "statement_type": extracted.get("statement_type")},
                     checks, cost)
    except DartError as exc:
        store.fail(rid, f"DART 원문을 받지 못함: {exc}", rr.cost_usd(MODEL, usage))
    except Exception as exc:  # noqa: BLE001 - 어떤 오류든 기록을 남김
        log.exception("감사보고서 추출 실패")
        cost = rr.cost_usd(MODEL, getattr(exc, "usage", None) or usage)
        store.fail(rid, f"{exc.__class__.__name__}: {exc}", cost)


def run_job(service, client, store, jobs: list[tuple[str, str, dict]]) -> None:
    for rid, corp_name, filing in jobs:
        extract_one(service, client, store, rid, corp_name, filing)


def ai_month_cost(app, ym: str) -> float:
    """이번 달 감사보고서 추출 비용(보고서 비용과 합쳐 월 예산을 계산할 때 씀)."""
    try:
        return app.extensions["extraction_store"].month_cost(ym)
    except (KeyError, UserStoreError):
        return 0.0


# ---------------------------------------------------------------- 7) 화면
bp = Blueprint("unlisted", __name__)


def _store() -> ExtractionStore:
    return current_app.extensions["extraction_store"]


@bp.route("/company/<corp_code>/extract", methods=["POST"])
def extract(corp_code: str):
    from .report_routes import can_manage
    if not can_manage():
        abort(403)
    if not (corp_code.isdigit() and len(corp_code) == 8):
        abort(400)
    back = redirect(url_for("main.company", corp_code=corp_code) + "#finance")
    if current_app.config["DEMO_MODE"]:
        flash("데모 모드에서는 감사보고서 추출을 할 수 없습니다.", "error")
        return back
    client = current_app.extensions.get("claude")
    if client is None:
        flash("Claude API 키(ANTHROPIC_API_KEY)가 없어 추출할 수 없습니다.", "error")
        return back
    service, store = current_app.extensions["service"], _store()
    if not store.users.persistent:
        flash("추출 결과를 저장할 DB(DATABASE_URL)가 없어 실행하지 않았습니다.", "error")
        return back
    try:
        info = service.company(corp_code)
        filings = service.audit_report_filings(corp_code)[:REPORTS_TO_EXTRACT]
        if not filings:
            flash("DART에서 이 회사의 감사보고서를 찾지 못했습니다.", "error")
            return back
        if store.running(corp_code):
            flash("이미 추출 중입니다. 1~2분 뒤 새로고침하세요.", "error")
            return back
        done = {r["rcept_no"] for r in store.done_for(corp_code)}
        todo = [f for f in filings if f["rcept_no"] not in done]
        if not todo:
            flash("최근 감사보고서는 이미 추출했습니다.", "ok")
            return back
        ym = now_text()[:7]
        from .report_routes import _store as report_store
        spent = report_store().month_cost(ym) + store.month_cost(ym)
        budget = current_app.config["AI_MONTHLY_BUDGET_USD"]
        estimate = EST_COST_PER_REPORT * len(todo)
        if spent + estimate > budget:
            flash(f"이번 달 AI 예산(${budget:.2f})을 넘게 됩니다. 지금까지 ${spent:.2f} 사용, 이번 예상 ${estimate:.2f}.", "error")
            return back
        jobs = [(store.start(corp_code, info["corp_name"], f, current_user() or "로컬"), info["corp_name"], f)
                for f in todo]
    except (UserStoreError, DartError) as exc:
        flash(f"추출을 시작하지 못했습니다: {exc}", "error")
        return back
    args = (service, client, store, jobs)
    if current_app.config.get("AI_SYNC"):
        run_job(*args)
    else:
        threading.Thread(target=run_job, args=args, daemon=True, name=f"extract-{corp_code}").start()
    flash(f"감사보고서 {len(todo)}건에서 재무제표 추출을 시작했습니다. 보통 1~2분 걸립니다. 잠시 뒤 새로고침하세요.", "ok")
    return back


@bp.route("/company/<corp_code>/extraction")
def detail(corp_code: str):
    if not (corp_code.isdigit() and len(corp_code) == 8):
        abort(400)
    try:
        records = _store().for_corp(corp_code)
    except UserStoreError:
        records = []
    if not records:
        abort(404)
    records.sort(key=lambda r: (int(r["fiscal_year"]), r["started_epoch"]), reverse=True)
    for r in records:
        r["url"] = viewer_url(r["rcept_no"])
    return render_template("extraction.html", records=records, corp_code=corp_code,
                           corp_name=records[0]["corp_name"], items=ITEMS, model_labels=rr.MODEL_LABELS)


def init_app(app):
    store = ExtractionStore(app.extensions["user_store"])
    app.extensions["extraction_store"] = store
    service = app.extensions["service"]

    def loader(corp_code: str) -> list[dict]:
        try:
            return store.done_for(corp_code)
        except UserStoreError:
            return []
    service.extracted = loader
    app.register_blueprint(bp)
