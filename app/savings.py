"""금융회사 전용 경보(F8) — 저축은행부터.

은행·저축은행은 고객 예금이 모두 '부채'라서 부채비율·이자보상배율·유동비율 같은 일반 기업 기준이 맞지 않습니다.
그래서 금융회사(업종코드 64~66 또는 이름에 '저축은행')는 일반 재무 규칙(R1~R5)과 Altman Z''를 빼고,

- 저축은행: 예금보험공사 '저축은행 주요 재무현황'(공공데이터포털 API, 분기별·79개사)의 건전성 지표로 판정합니다.
  S1 BIS 총자본비율 · S2 고정이하여신비율 · S3 연체율 · S4 수익성(당기순이익·ROA) · S5 유동성비율
  + 공시 규칙(R6 감사의견 ~ R11 휴·폐업)은 그대로.
- 그 밖의 금융회사(은행·보험·증권 등): 아직 전용 지표가 없어 위험 등급을 '평가 제외'로 두고 공시 규칙만 보여 줍니다.

기준값(코드로 판정, AI 없음)
- BIS: 감독규정 규제비율(자산 1조 원 이상 8%, 미만 7%) 미만이면 경고 + 즉시 '위험'(적기시정조치 대상 수준),
  규제비율 + 3%p 미만이면 주의(1조 원 이상은 당국 권고치 11%와 같음)
- 고정이하여신비율·연체율: 같은 분기 전체 저축은행 중 상위 10% 이상이면 경고, 상위 25% 이상이면 주의
- 수익성: 당기순손실이면 주의, ROA -1% 미만이면 경고
- 유동성비율: 규제비율 100% 미만이면 경고, 120% 미만이면 주의
"""
import json
import re
import statistics
import xml.etree.ElementTree as ET
from datetime import date

import requests
from flask import Blueprint, abort, current_app, redirect, render_template, request, url_for

from .early_warning import CAUTION, OK, UNKNOWN, WARN, RuleResult, risk_grade

KDIC_URL = "https://apis.data.go.kr/B190017/service/GetSavingsBankFinanceService/getFinanceStateList"
SOURCE = "예금보험공사 '저축은행 주요 재무현황'(공공데이터포털)"
FIELDS = {  # 응답 칸 → (이름, 단위)
    "bisTotCptRto": ("BIS 총자본비율", "%"),
    "nplRto": ("고정이하여신비율", "%"),
    "ovduRt": ("연체율", "%"),
    "roa": ("ROA", "%"),
    "roe": ("ROE", "%"),
    "lqdtRto": ("유동성비율", "%"),
    "totAstAmt": ("총자산", "억 원"),
    "lnAmt": ("대출금", "억 원"),
    "cnprfAmt": ("당기순이익", "억 원"),
}
AMOUNT_FIELDS = ("totAstAmt", "lnAmt", "cnprfAmt")
QUARTER_MONTHS = (3, 6, 9, 12)
CACHE_OK = 7 * 24 * 3600
CACHE_EMPTY = 24 * 3600
LATIN = {"A": "에이", "B": "비", "C": "씨", "D": "디", "E": "이", "F": "에프", "G": "지", "H": "에이치", "I": "아이",
         "J": "제이", "K": "케이", "L": "엘", "M": "엠", "N": "엔", "O": "오", "P": "피", "Q": "큐", "R": "알",
         "S": "에스", "T": "티", "U": "유", "V": "브이", "W": "더블유", "X": "엑스", "Y": "와이", "Z": "지"}
FINANCIAL_KSIC = ("64", "65", "66")


class KdicError(Exception):
    pass


def is_financial(info: dict) -> bool:
    return str(info.get("induty_code") or "").startswith(FINANCIAL_KSIC) or is_savings_bank(info)


def is_savings_bank(info: dict) -> bool:
    return "저축은행" in (info.get("corp_name") or "")


def normalize_name(name: str) -> str:
    """'(주)SBI저축은행' 과 '에스비아이저축은행'이 같게: 회사 형태·공백을 빼고 영문자를 한글 읽기로."""
    text = re.sub(r"주식회사|\(주\)|㈜|\(株\)|상호", "", name or "")
    text = "".join(LATIN.get(ch.upper(), ch) if ch.isascii() and ch.isalpha() else ch for ch in text)
    return re.sub(r"[\s·.,()\-]", "", text)


def quarters_before(today: date, n: int) -> list[str]:
    """오늘 이전 분기말 연월(YYYYMM) n개, 최근부터."""
    y, m = today.year, today.month
    out = []
    q = max((qm for qm in QUARTER_MONTHS if qm < m), default=None)
    if q is None:
        y, q = y - 1, 12
    while len(out) < n:
        out.append(f"{y}{q:02d}")
        idx = QUARTER_MONTHS.index(q)
        if idx == 0:
            y, q = y - 1, 12
        else:
            q = QUARTER_MONTHS[idx - 1]
    return out


def _num(value) -> float | None:
    if value in (None, "", "-"):
        return None
    try:
        return float(str(value).replace(",", ""))
    except ValueError:
        return None


def _find_rows(data) -> list[dict]:
    """응답 JSON 어디에 있든 'finIstNm'이 있는 항목 목록을 찾습니다(응답 모양이 바뀌어도 동작하도록)."""
    if isinstance(data, list):
        if data and all(isinstance(x, dict) for x in data) and any("finIstNm" in x for x in data):
            return data
        for x in data:
            found = _find_rows(x)
            if found:
                return found
    elif isinstance(data, dict):
        if "finIstNm" in data:
            return [data]
        for v in data.values():
            found = _find_rows(v)
            if found:
                return found
    return []


class KdicClient:
    def __init__(self, api_key: str, timeout: float = 20.0, session: requests.Session | None = None):
        if not api_key:
            raise ValueError("공공데이터포털 키가 비어 있습니다.")
        self.api_key, self.timeout = api_key, timeout
        self.session = session or requests.Session()

    def quarter(self, ym: str) -> list[dict]:
        """그 분기 전체 저축은행 지표. 자료가 아직 없으면 빈 목록."""
        try:
            res = self.session.get(KDIC_URL, params={"ServiceKey": self.api_key, "pageNo": 1, "numOfRows": 300,
                                                      "resultType": "json", "ym": ym}, timeout=self.timeout)
        except requests.RequestException as exc:  # 주소에 키가 있어 오류 글은 숨김
            raise KdicError(f"예금보험공사 자료를 받지 못했습니다({exc.__class__.__name__}).") from exc
        if res.status_code >= 400:
            hint = {401: "인증키가 아직 등록되지 않았거나 활용신청이 안 됨", 403: "인증키가 아직 등록되지 않았거나 활용신청이 안 됨",
                    404: "요청 주소가 바뀌었을 수 있음", 429: "하루 호출 한도 초과"}.get(res.status_code, "공공데이터포털 서버 문제일 수 있음")
            raise KdicError(f"예금보험공사 자료를 받지 못했습니다(HTTP {res.status_code} — {hint}).")
        text = res.text.strip()
        if text.startswith("<"):
            try:
                root = ET.fromstring(text)
            except ET.ParseError as exc:
                raise KdicError("예금보험공사 응답을 읽지 못했습니다.") from exc
            msg = root.findtext(".//returnAuthMsg") or root.findtext(".//errMsg")
            code = root.findtext(".//resultCode") or root.findtext(".//returnReasonCode")
            if msg or (code and code not in ("00", "0")):
                raise KdicError(f"예금보험공사 API 오류: {msg or code} (공공데이터포털에서 이 API 활용신청을 했는지, "
                               "키를 '일반 인증키(Decoding)'로 넣었는지 확인)")
            return [{child.tag: (child.text or "").strip() for child in item} for item in root.iter("item")]
        try:
            return _find_rows(json.loads(text))
        except ValueError as exc:
            raise KdicError("예금보험공사 응답을 읽지 못했습니다.") from exc


class SavingsService:
    def __init__(self, db, client: KdicClient | None, mapping_get=None):
        self.db, self.client = db, client
        self.mapping_get = mapping_get or (lambda corp_code: None)

    def quarter(self, ym: str) -> list[dict]:
        key = f"kdic:{ym}"
        rows = self.db.cache_get(key, CACHE_OK)
        if rows is None:
            rows = self.db.cache_get(key + ":empty", CACHE_EMPTY)
            if rows is not None:
                return []
            rows = self.client.quarter(ym)
            self.db.cache_set(key if rows else key + ":empty", rows)
        return rows

    def recent(self, today: date, n: int = 4) -> list[tuple[str, list[dict]]]:
        """자료가 있는 최근 분기 n개 [(YYYYMM, 전체 저축은행 목록)]. 최근 분기 자료는 몇 달 늦게 올라옵니다."""
        out = []
        for ym in quarters_before(today, n + 4):
            rows = self.quarter(ym)
            if rows:
                out.append((ym, rows))
            if len(out) == n:
                break
        return out

    @staticmethod
    def match(corp_name: str, rows: list[dict], code: str | None = None) -> dict | None:
        if code:
            return next((r for r in rows if r.get("finIstCd") == code), None)
        target = normalize_name(corp_name)
        exact = [r for r in rows if normalize_name(r.get("finIstNm", "")) == target]
        if exact:
            return exact[0]
        loose = [r for r in rows if target and (target in normalize_name(r.get("finIstNm", ""))
                                                or normalize_name(r.get("finIstNm", "")) in target)]
        return loose[0] if len(loose) == 1 else None

    def evaluate(self, info: dict, today: date | None = None) -> tuple[list[RuleResult], dict]:
        """(S1~S5 규칙, 화면용 정보). 자료가 없으면 규칙은 모두 '확인 불가'."""
        today = today or date.today()
        view = {"source": SOURCE, "quarters": [], "bank": None, "error": None, "candidates": [], "manual": False}
        if self.client is None:
            view["error"] = "공공데이터포털 키(DATA_GO_KR_KEY)가 없어 저축은행 지표를 가져오지 않았습니다."
            return unknown_rules(view["error"]), view
        try:
            recent = self.recent(today)
        except KdicError as exc:
            view["error"] = str(exc)
            return unknown_rules(str(exc)), view
        if not recent:
            view["error"] = "예금보험공사 자료가 비어 있습니다."
            return unknown_rules(view["error"]), view
        code = self.mapping_get(info["corp_code"])
        latest_ym, latest_rows = recent[0]
        bank = self.match(info.get("corp_name", ""), latest_rows, code)
        view["candidates"] = sorted(({"code": r.get("finIstCd"), "name": r.get("finIstNm", "")} for r in latest_rows),
                                    key=lambda c: c["name"])
        view["manual"] = bool(code)
        if bank is None:
            view["error"] = "예금보험공사 자료에서 이 저축은행을 자동으로 찾지 못했습니다(이름이 다를 수 있음)."
            return unknown_rules(view["error"]), view
        cd = bank.get("finIstCd")
        for ym, rows in recent:
            row = next((r for r in rows if r.get("finIstCd") == cd), None) or self.match(bank.get("finIstNm", ""), rows)
            view["quarters"].append({"ym": ym, "values": values_of(row, rows) if row else None,
                                     "industry": industry_stats(rows)})
        view["bank"] = {"code": cd, "name": bank.get("finIstNm")}
        latest = view["quarters"][0]
        return savings_rules(latest["values"], latest["industry"], latest_ym), view


def _amount_unit(rows: list[dict]) -> float:
    """금액 단위 추정: 총자산 중앙값이 10억보다 크면 '원', 아니면 '백만원'으로 보고 억 원으로 바꿀 배수."""
    assets = [v for v in (_num(r.get("totAstAmt")) for r in rows) if v]
    if assets and statistics.median(assets) > 1e9:
        return 1 / 1e8
    return 1 / 100


def values_of(row: dict, rows: list[dict]) -> dict:
    mult = _amount_unit(rows)
    out = {}
    for key in FIELDS:
        v = _num(row.get(key))
        out[key] = (v * mult if v is not None else None) if key in AMOUNT_FIELDS else v
    return out


def industry_stats(rows: list[dict]) -> dict:
    """업계 중앙값과 75%·90% 지점(고정이하여신비율·연체율은 높을수록 나쁨)."""
    stats = {"count": len(rows)}
    for key in ("bisTotCptRto", "nplRto", "ovduRt", "roa", "lqdtRto"):
        vals = sorted(v for v in (_num(r.get(key)) for r in rows) if v is not None)
        if len(vals) >= 5:
            q = statistics.quantiles(vals, n=20)  # 5% 간격
            stats[key] = {"median": statistics.median(vals), "p75": q[14], "p90": q[17]}
    return stats


def _fmt(v, unit="%"):
    return "—" if v is None else (f"{v:,.2f}{unit}" if unit == "%" else f"{v:,.0f}{unit}")


def unknown_rules(reason: str) -> list[RuleResult]:
    rules = []
    for rid, title, crit in RULE_DEFS:
        r = RuleResult(rid, "건전성", title, crit)
        r.status, r.detail = UNKNOWN, reason
        rules.append(r)
    return rules


RULE_DEFS = [
    ("S1", "BIS 총자본비율", "경고+즉시 '위험': 규제비율 미만(자산 1조 원 이상 8%, 미만 7%) · 주의: 규제비율 + 3%p 미만"),
    ("S2", "고정이하여신비율", "주의: 같은 분기 저축은행 중 상위 25% · 경고: 상위 10%"),
    ("S3", "연체율", "주의: 같은 분기 저축은행 중 상위 25% · 경고: 상위 10%"),
    ("S4", "수익성(당기순이익·ROA)", "주의: 당기순손실 · 경고: ROA -1% 미만"),
    ("S5", "유동성비율", "경고: 규제비율 100% 미만 · 주의: 120% 미만"),
]


def savings_rules(v: dict, ind: dict, ym: str) -> list[RuleResult]:
    period = f"{ym[:4]}년 {int(ym[4:])}월말"
    ev = [{"label": f"{SOURCE} {period}", "url": None}]
    rules = []
    by_id = {rid: (title, crit) for rid, title, crit in RULE_DEFS}

    def make(rid):
        title, crit = by_id[rid]
        r = RuleResult(rid, "건전성", title, crit)
        r.evidence = list(ev)
        return r

    r = make("S1")
    bis, assets = v.get("bisTotCptRto"), v.get("totAstAmt")
    big = assets is not None and assets >= 10_000  # 억 원 → 1조 원
    floor = 8.0 if big else 7.0
    if bis is None:
        r.status, r.detail = UNKNOWN, "BIS 비율 자료 없음"
    elif bis < floor:
        r.status, r.immediate_danger = WARN, True
        r.detail = f"{period} {_fmt(bis)} — 규제비율 {floor:.0f}% 미만(적기시정조치 대상 수준)"
    elif bis < floor + 3:
        r.status, r.detail = CAUTION, f"{period} {_fmt(bis)} — 규제비율 {floor:.0f}%까지 여유 3%p 미만"
    else:
        r.status, r.detail = OK, f"{period} {_fmt(bis)} (규제비율 {floor:.0f}%)"
    rules.append(r)

    for rid, key, label in (("S2", "nplRto", "고정이하여신비율"), ("S3", "ovduRt", "연체율")):
        r = make(rid)
        x, s = v.get(key), ind.get(key)
        if x is None or not s:
            r.status, r.detail = UNKNOWN, f"{label} 자료 없음"
        else:
            tail = f"(업계 중앙값 {_fmt(s['median'])}, 상위 25% {_fmt(s['p75'])}, 상위 10% {_fmt(s['p90'])})"
            if x >= s["p90"]:
                r.status = WARN
            elif x >= s["p75"]:
                r.status = CAUTION
            else:
                r.status = OK
            r.detail = f"{period} {_fmt(x)} {tail}"
        rules.append(r)

    r = make("S4")
    ni, roa = v.get("cnprfAmt"), v.get("roa")
    if ni is None and roa is None:
        r.status, r.detail = UNKNOWN, "수익성 자료 없음"
    elif roa is not None and roa < -1:
        r.status, r.detail = WARN, f"{period} ROA {_fmt(roa)}, 당기순이익 {_fmt(ni, '억 원')}"
    elif (ni is not None and ni < 0) or (roa is not None and roa < 0):
        r.status, r.detail = CAUTION, f"{period} 당기순손실 {_fmt(ni, '억 원')} (ROA {_fmt(roa)})"
    else:
        r.status, r.detail = OK, f"{period} 당기순이익 {_fmt(ni, '억 원')} (ROA {_fmt(roa)})"
    rules.append(r)

    r = make("S5")
    lq = v.get("lqdtRto")
    if lq is None:
        r.status, r.detail = UNKNOWN, "유동성비율 자료 없음"
    elif lq < 100:
        r.status, r.detail = WARN, f"{period} {_fmt(lq)} — 규제비율 100% 미만"
    elif lq < 120:
        r.status, r.detail = CAUTION, f"{period} {_fmt(lq)} — 규제비율 100%까지 여유 적음"
    else:
        r.status, r.detail = OK, f"{period} {_fmt(lq)} (규제비율 100%)"
    rules.append(r)
    return rules


# ---------------------------------------------------------------- 저축은행 전체 화면(/savings)
SORTS = {
    "risk": "위험한 순",
    "bis": "BIS 낮은 순",
    "npl": "고정이하여신 높은 순",
    "ovdu": "연체율 높은 순",
    "assets": "자산 큰 순",
    "name": "이름순",
}


def _sort_key(sort: str):
    big = float("inf")
    keys = {
        "risk": lambda b: (-b["grade"]["level"], -b["grade"]["score"], b["name"]),
        "bis": lambda b: (b["values"]["bisTotCptRto"] if b["values"]["bisTotCptRto"] is not None else big, b["name"]),
        "npl": lambda b: (-(b["values"]["nplRto"] or -big), b["name"]),
        "ovdu": lambda b: (-(b["values"]["ovduRt"] or -big), b["name"]),
        "assets": lambda b: (-(b["values"]["totAstAmt"] or -big), b["name"]),
        "name": lambda b: b["name"],
    }
    return keys.get(sort, keys["risk"])


def bank_overview(recent: list[tuple[str, list[dict]]], sort: str = "risk", query: str = "") -> dict:
    """최근 분기 전체 저축은행의 지표·경보(S1~S5)·건전성 등급, 직전 분기 대비 변화."""
    ym, rows = recent[0]
    prev_ym, prev_rows = recent[1] if len(recent) > 1 else (None, [])
    ind = industry_stats(rows)
    prev_by = {r.get("finIstCd"): r for r in prev_rows}
    banks = []
    for row in rows:
        values = values_of(row, rows)
        rules = savings_rules(values, ind, ym)
        prev = prev_by.get(row.get("finIstCd"))
        pv = values_of(prev, prev_rows) if prev else {}
        delta = {k: (values[k] - pv[k]) if values.get(k) is not None and pv.get(k) is not None else None
                 for k in ("bisTotCptRto", "nplRto", "ovduRt")}
        banks.append({"code": row.get("finIstCd"), "name": row.get("finIstNm", ""), "values": values, "delta": delta,
                      "rules": rules, "grade": risk_grade(rules, []),
                      "alerts": [r for r in rules if r.status in (WARN, CAUTION)]})
    counts = {label: sum(1 for b in banks if b["grade"]["label"] == label) for label in ("위험", "주의", "관심", "정상")}
    q = normalize_name(query)
    shown = [b for b in banks if not q or q in normalize_name(b["name"])]
    shown.sort(key=_sort_key(sort))
    return {"ym": ym, "prev_ym": prev_ym, "banks": shown, "total": len(banks), "counts": counts, "industry": ind}


def view_for_bank(recent: list[tuple[str, list[dict]]], code: str) -> dict | None:
    """한 저축은행의 분기별 지표(기업 화면의 건전성 카드와 같은 모양). 없으면 None."""
    latest = next((r for r in recent[0][1] if r.get("finIstCd") == code), None)
    if latest is None:
        return None
    view = {"source": SOURCE, "quarters": [], "bank": {"code": code, "name": latest.get("finIstNm")},
            "error": None, "candidates": [], "manual": False}
    for ym, rows in recent:
        row = next((r for r in rows if r.get("finIstCd") == code), None)
        view["quarters"].append({"ym": ym, "values": values_of(row, rows) if row else None,
                                 "industry": industry_stats(rows)})
    return view


def dart_links(db, banks: list[dict]) -> dict[str, str]:
    """예금보험공사 코드 → DART 고유번호(이름이 같은 회사). 기업 화면(공시 경보)으로 가는 링크에 씁니다."""
    try:
        corps = db.search_corps("저축은행", limit=1000)
    except Exception:  # noqa: BLE001 - 회사 목록이 아직 없으면 링크만 빠짐
        return {}
    by_name = {}
    for c in corps:
        by_name.setdefault(normalize_name(c["corp_name"]), c["corp_code"])
    return {b["code"]: by_name[normalize_name(b["name"])] for b in banks if normalize_name(b["name"]) in by_name}


def panel_from_view(view: dict | None, kind: str = "savings", can_manage: bool = False, corp_code: str | None = None) -> dict:
    """건전성 카드(_savings.html)에 넘길 값: 분기 표(오래된 분기부터)와 추이 그래프."""
    from .charts import ratio_chart
    panel = {"kind": kind, "view": view, "rows": [], "charts": [], "can_manage": can_manage, "corp_code": corp_code}
    if kind != "savings" or not view or not view["quarters"]:
        return panel
    quarters = list(reversed(view["quarters"]))
    labels = [f"{q['ym'][2:4]}.{q['ym'][4:]}" for q in quarters]
    panel["labels"] = labels
    latest_ind = view["quarters"][0]["industry"]
    for key, (name, unit) in FIELDS.items():
        values = [(q["values"] or {}).get(key) for q in quarters]
        median = (latest_ind.get(key) or {}).get("median")
        panel["rows"].append({"key": key, "name": name, "unit": unit, "vals": values, "median": median})
    for key, title, ref, ref_label in (("bisTotCptRto", "BIS 총자본비율", None, ""), ("nplRto", "고정이하여신비율", None, ""),
                                       ("ovduRt", "연체율", None, ""), ("lqdtRto", "유동성비율", 100, "규제 100%")):
        if key == "bisTotCptRto":
            assets = (view["quarters"][0]["values"] or {}).get("totAstAmt")
            ref = 8 if assets is not None and assets >= 10_000 else 7
            ref_label = f"규제 {ref}%"
        values = [(q["values"] or {}).get(key) for q in quarters]
        if any(v is not None for v in values):
            panel["charts"].append(ratio_chart(title, "%", labels, values, "line", ref, ref_label))
    return panel


def _recent_or_error():
    service = current_app.extensions["service"].savings
    if current_app.config["DEMO_MODE"]:
        return None, "데모 모드에서는 저축은행 자료를 가져오지 않습니다(.env에 DART_API_KEY와 DATA_GO_KR_KEY를 넣으면 실제 자료)."
    if service is None or service.client is None:
        return None, "공공데이터포털 키(DATA_GO_KR_KEY)가 없어 저축은행 자료를 가져오지 못했습니다."
    try:
        recent = service.recent(date.today())
    except KdicError as exc:
        return None, str(exc)
    if not recent:
        return None, "예금보험공사 자료가 비어 있습니다."
    return recent, None


EXCLUDED_GRADE = {"label": "평가 제외", "level": 0, "score": 0, "z_score": None, "z_zone": "해당 없음",
                  "immediate": False, "model": "excluded"}


bp = Blueprint("savings", __name__)


@bp.get("/savings")
def bank_list():
    sort = request.args.get("sort", "risk")
    sort = sort if sort in SORTS else "risk"
    query = request.args.get("q", "").strip()[:40]
    recent, error = _recent_or_error()
    data = bank_overview(recent, sort, query) if recent else None
    links = dart_links(current_app.extensions["service"].db, data["banks"]) if data else {}
    return render_template("savings_list.html", data=data, error=error, sort=sort, sorts=SORTS, query=query,
                           links=links, source=SOURCE)


@bp.get("/savings/<fin_cd>")
def bank_detail(fin_cd: str):
    if not re.fullmatch(r"[0-9A-Za-z]{1,20}", fin_cd):
        abort(404)
    recent, error = _recent_or_error()
    if error:
        return render_template("error.html", message=error), 502
    overview = bank_overview(recent)
    bank = next((b for b in overview["banks"] if b["code"] == fin_cd), None)
    if bank is None:
        abort(404)
    from .watchlist import note_grade
    note_grade(f"sb:{fin_cd}", bank["grade"])  # 관심 목록의 '최근 확인 등급'을 새로
    panel = panel_from_view(view_for_bank(recent, fin_cd))
    link = dart_links(current_app.extensions["service"].db, [bank]).get(fin_cd)
    from .jump import institution_targets
    targets = institution_targets(bank["rules"], "sb", [row["key"] for row in panel["rows"]]
                                  if not (panel.get("view") or {}).get("error") else [])
    return render_template("savings_detail.html", bank=bank, savings=panel, link=link, ym=overview["ym"], targets=targets,
                           total=overview["total"])


@bp.post("/company/<corp_code>/savings-match")
def set_match(corp_code: str):
    """자동 매칭이 틀리거나 실패했을 때 관리자가 예금보험공사 목록에서 직접 고릅니다(빈 값이면 자동으로 되돌림)."""
    from .report_routes import can_manage
    if not (corp_code.isdigit() and len(corp_code) == 8):
        abort(400)
    if not can_manage() or current_app.config["DEMO_MODE"]:
        abort(403)
    code = (request.form.get("fin_cd") or "").strip()
    if code and not re.fullmatch(r"[0-9A-Za-z]{1,20}", code):
        abort(400)
    current_app.extensions["data_store"].put(f"sbmatch:{corp_code}", code or None)
    return redirect(url_for("main.company", corp_code=corp_code) + "#savings")


def init_app(app):
    key = app.config.get("DATA_GO_KR_KEY", "")
    client = app.config.get("KDIC_CLIENT") or (KdicClient(key) if key and not app.config["DEMO_MODE"] else None)
    service = app.extensions["service"]

    def mapping_get(corp_code):
        try:
            return app.extensions["data_store"].get(f"sbmatch:{corp_code}")
        except Exception:  # noqa: BLE001 - 저장소 오류면 자동 매칭만
            return None
    service.savings = SavingsService(service.db, client, mapping_get)
    app.register_blueprint(bp)
