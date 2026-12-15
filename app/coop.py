"""상호금융(신협·농협) 건전성 — 금융위원회 금융통계 공공데이터 API(조합별).

공공데이터포털 '금융위원회_금융통계신용협동조합정보'(15061337)와 '…농업협동조합정보'(15061344)의
'주요경영지표조회'는 한 번 부르면 여신건전성·수익성·유동성 표(tableList)를 함께 돌려줍니다(2026-12-15 실제 응답 확인).
조합마다 고정이하여신비율, 대손충당금 적립비율, 총자산·자기자본, 당기순이익, 수지비율, 고정자산비율 등이 있고,
순자본비율·연체율은 없습니다. 그래서 감독 규제비율 대신 같은 업권 안의 상대 위치와 회계상 분명한 신호(적자,
충당금 미달, 자본잠식)로 판정합니다(AI 없음).

규칙
- C1 자기자본비율(자기자본 ÷ 총자산, 출자금 포함): 0% 미만(자본잠식) 경고+즉시 '위험', 업권 하위 10% 경고, 25% 주의
- C2 고정이하여신비율: 업권 상위 10% 경고, 25% 주의
- C3 대손충당금 적립비율(요적립액 대비): 100% 미만 경고(쌓아야 할 충당금 미달)
- C4 수익성: 당기순손실 주의, 연환산 ROA -1% 미만 경고
- C5 고정자산비율(고정자산 ÷ 자기자본): 업권 상위 10% 경고, 25% 주의
"""
import json
import re
import statistics
import xml.etree.ElementTree as ET
from datetime import date

import requests

from .early_warning import CAUTION, OK, UNKNOWN, WARN, RuleResult, risk_grade
from .savings import normalize_name, quarters_before

BASE = "https://apis.data.go.kr/1160100/service/"
KINDS = {
    "cu": {"name": "신협", "path": "GetCredUnioInfoService/getCredUnioKeyManaIndi",
           "source": "금융위원회 '금융통계 신용협동조합정보'(공공데이터포털)", "suffix": "신협"},
    "agri": {"name": "농협", "path": "GetAgriCoopInfoService/getAgriCoopKeyManaIndi",
             "source": "금융위원회 '금융통계 농업협동조합정보'(공공데이터포털)", "suffix": ""},
}
PAGE = 1000
MAX_PAGES = 30
CACHE_OK = 7 * 24 * 3600
CACHE_EMPTY = 24 * 3600
ITEMS = {  # 화면 칸 → 응답 지표 이름(앞의 것부터 찾음)
    "npl": ("고정이하여신비율",),
    "provision": ("대손충당금 적립비율(요적립액 대비)", "대손충당금 적립비율"),
    "loans": ("총여신",),
    "assets": ("총자산(말잔)", "총자산"),
    "equity": ("자기자본(말잔)", "자기자본"),
    "net_income": ("당기순이익",),
    "cost_income": ("수지비율",),
    "fixed_asset": ("고정자산비율",),
}
LABELS = {"capital": "자기자본비율(출자금 포함)", "npl": "고정이하여신비율", "provision": "대손충당금 적립비율",
          "roa": "ROA(연환산)", "cost_income": "수지비율", "fixed_asset": "고정자산비율",
          "assets": "총자산(억 원)", "net_income": "당기순이익(억 원, 누적)"}


class CoopError(Exception):
    pass


def _num(value):
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _item_fields(item: dict) -> tuple[str | None, float | None]:
    """응답 줄에서 (지표 이름, 값). 표마다 칸 이름이 달라(cdlSdnsItemCdNm, pfbtItemCdNm, cdlSdnsDcdNm …) 모양으로 찾습니다."""
    name = next((v for k, v in item.items() if k.endswith("Nm") and k != "fncoNm"), None)
    value = next((v for k, v in item.items() if k.endswith(("ValCtt", "ClsfAmt", "Amt", "Ctt"))), None)
    return name, _num(value)


class CoopClient:
    def __init__(self, api_key: str, timeout: float = 60.0, session: requests.Session | None = None):
        if not api_key:
            raise ValueError("공공데이터포털 키가 비어 있습니다.")
        self.api_key, self.timeout = api_key, timeout
        self.session = session or requests.Session()

    def _page(self, path: str, ym: str, page: int) -> list[tuple[str, int, list[dict]]]:
        params = {"serviceKey": self.api_key, "resultType": "json", "pageNo": page, "numOfRows": PAGE, "basYm": ym}
        try:
            res = self.session.get(BASE + path, params=params, timeout=self.timeout)
        except requests.RequestException as exc:  # 주소에 키가 있어 오류 글은 숨김
            raise CoopError(f"금융위원회 자료를 받지 못했습니다({exc.__class__.__name__}).") from exc
        if res.status_code >= 400:
            raise CoopError(f"금융위원회 자료를 받지 못했습니다(HTTP {res.status_code}).")
        text = res.text.strip()
        if text.startswith("<"):
            try:
                root = ET.fromstring(text)
            except ET.ParseError as exc:
                raise CoopError("금융위원회 응답을 읽지 못했습니다.") from exc
            msg = root.findtext(".//returnAuthMsg") or root.findtext(".//errMsg") or root.findtext(".//resultMsg")
            raise CoopError(f"금융위원회 API 오류: {msg} (공공데이터포털에서 이 API 활용신청을 했는지 확인)")
        try:
            data = json.loads(text)["response"]
        except (ValueError, KeyError) as exc:
            raise CoopError("금융위원회 응답을 읽지 못했습니다.") from exc
        header = data.get("header") or {}
        if header.get("resultCode") not in (None, "00", "0"):
            raise CoopError(f"금융위원회 API 오류: {header.get('resultMsg') or header.get('resultCode')}")
        out = []
        for t in (data.get("body") or {}).get("tableList") or []:
            items = (t.get("items") or {}).get("item") or []
            out.append((t.get("title") or "", int(t.get("totalCount") or 0), items if isinstance(items, list) else [items]))
        return out

    def month(self, kind: str, ym: str) -> dict:
        """그 기준년월의 조합별 지표 {금융회사코드: {"name": 이름, "items": {지표: 값}}}. 자료가 없으면 빈 dict."""
        path = KINDS[kind]["path"]
        result: dict[str, dict] = {}
        for page in range(1, MAX_PAGES + 1):
            tables = self._page(path, ym, page)
            for _title, _total, items in tables:
                for item in items:
                    code = item.get("fncoCd")
                    name, value = _item_fields(item)
                    if not code or not name:
                        continue
                    rec = result.setdefault(code, {"name": (item.get("fncoNm") or "").strip(), "items": {}})
                    rec["items"][name.strip()] = value
            if not tables or all(page * PAGE >= total for _t, total, _i in tables):
                break
        return result


def metrics_of(rec: dict, ym: str) -> dict:
    items = rec["items"]

    def pick(key):
        for label in ITEMS[key]:
            if label in items:
                return items[label]
        return None
    m = {key: pick(key) for key in ITEMS}
    assets, equity, ni = m["assets"], m["equity"], m["net_income"]
    m["capital"] = equity / assets * 100 if assets and equity is not None else None
    months = int(ym[4:]) or 12
    m["roa"] = ni / assets * 100 * 12 / months if assets and ni is not None else None
    for key in ("assets", "equity", "loans", "net_income"):  # 원 → 억 원
        if m[key] is not None:
            m[key] = m[key] / 1e8
    return m


def industry_stats(all_metrics: list[dict]) -> dict:
    stats = {"count": len(all_metrics)}
    for key in ("capital", "npl", "fixed_asset", "roa", "provision"):
        vals = sorted(v for v in (m.get(key) for m in all_metrics) if v is not None)
        if len(vals) >= 10:
            q = statistics.quantiles(vals, n=20)
            stats[key] = {"median": statistics.median(vals), "p10": q[1], "p25": q[4], "p75": q[14], "p90": q[17]}
    return stats


RULE_DEFS = [
    ("C1", "자기자본비율(출자금 포함)", "경고+즉시 '위험': 0% 미만(자본잠식) · 경고: 업권 하위 10% · 주의: 하위 25%"),
    ("C2", "고정이하여신비율", "경고: 업권 상위 10% · 주의: 상위 25%"),
    ("C3", "대손충당금 적립비율", "경고: 100% 미만(쌓아야 할 충당금 미달)"),
    ("C4", "수익성(당기순이익·ROA)", "주의: 당기순손실 · 경고: 연환산 ROA -1% 미만"),
    ("C5", "고정자산비율", "경고: 업권 상위 10% · 주의: 상위 25%(자기자본에 비해 건물·토지 등이 많음)"),
]


def coop_rules(m: dict, ind: dict, ym: str, kind: str) -> list[RuleResult]:
    period = f"{ym[:4]}년 {int(ym[4:])}월말"
    ev = [{"label": f"{KINDS[kind]['source']} {period}", "url": None}]
    defs = {rid: (t, c) for rid, t, c in RULE_DEFS}
    rules = []

    def make(rid):
        r = RuleResult(rid, "건전성", *defs[rid])
        r.evidence = list(ev)
        return r

    def fmt(v):
        return "—" if v is None else f"{v:,.2f}%"

    def rel(rid, key, higher_bad):
        r = make(rid)
        x, s = m.get(key), ind.get(key)
        if x is None or not s:
            r.status, r.detail = UNKNOWN, f"{defs[rid][0]} 자료 없음"
            return r
        if higher_bad:
            r.status = WARN if x >= s["p90"] else CAUTION if x >= s["p75"] else OK
            tail = f"(업권 중앙값 {fmt(s['median'])}, 상위 25% {fmt(s['p75'])}, 상위 10% {fmt(s['p90'])})"
        else:
            r.status = WARN if x <= s["p10"] else CAUTION if x <= s["p25"] else OK
            tail = f"(업권 중앙값 {fmt(s['median'])}, 하위 25% {fmt(s['p25'])}, 하위 10% {fmt(s['p10'])})"
        r.detail = f"{period} {fmt(x)} {tail}"
        return r

    r = rel("C1", "capital", higher_bad=False)
    if m.get("capital") is not None and m["capital"] < 0:
        r.status, r.immediate_danger = WARN, True
        r.detail = f"{period} {fmt(m['capital'])} — 자기자본이 마이너스(자본잠식)"
    rules.append(r)
    rules.append(rel("C2", "npl", higher_bad=True))

    r = make("C3")
    p = m.get("provision")
    if p is None:
        r.status, r.detail = UNKNOWN, "대손충당금 적립비율 자료 없음"
    else:
        r.status = WARN if p < 100 else OK
        r.detail = f"{period} {fmt(p)}" + (" — 쌓아야 할 충당금(요적립액)보다 적음" if p < 100 else "")
    rules.append(r)

    r = make("C4")
    ni, roa = m.get("net_income"), m.get("roa")
    if ni is None and roa is None:
        r.status, r.detail = UNKNOWN, "수익성 자료 없음"
    else:
        ni_text = f"당기순이익 {ni:,.1f}억 원" if ni is not None else "당기순이익 —"
        r.status = WARN if roa is not None and roa < -1 else CAUTION if (ni is not None and ni < 0) else OK
        r.detail = f"{period} {ni_text} (연환산 ROA {fmt(roa)}, 수지비율 {fmt(m.get('cost_income'))})"
    rules.append(r)
    rules.append(rel("C5", "fixed_asset", higher_bad=True))
    return rules


class CoopService:
    def __init__(self, db, client: CoopClient | None):
        self.db, self.client = db, client

    def month(self, kind: str, ym: str) -> dict:
        key = f"coop:{kind}:{ym}"
        data = self.db.cache_get(key, CACHE_OK)
        if data is not None:
            return data
        if self.db.cache_get(key + ":empty", CACHE_EMPTY) is not None:
            return {}
        data = self.client.month(kind, ym)
        self.db.cache_set(key if data else key + ":empty", data or 1)
        return data

    def recent(self, kind: str, today: date) -> list[tuple[str, dict]]:
        """자료가 있는 최근 두 기준월 [(YYYYMM, 조합별 자료)]. 공시는 분기·반기말 기준이라 분기말만 찾습니다."""
        out = []
        for ym in quarters_before(today, 8):
            data = self.month(kind, ym)
            if data:
                out.append((ym, data))
            if len(out) == 2:
                break
        return out

    def overview(self, kind: str, today: date | None = None) -> dict:
        today = today or date.today()
        recent = self.recent(kind, today)
        if not recent:
            raise CoopError("금융위원회 자료가 비어 있습니다.")
        ym, data = recent[0]
        prev_ym, prev = recent[1] if len(recent) > 1 else (None, {})
        metrics = {code: metrics_of(rec, ym) for code, rec in data.items()}
        ind = industry_stats(list(metrics.values()))
        orgs = []
        for code, rec in data.items():
            m = metrics[code]
            if m.get("npl") is None and m.get("assets") is None:
                continue  # 지점 등 지표가 비어 있는 줄
            pm = metrics_of(prev[code], prev_ym) if code in prev else {}
            delta = {k: (m[k] - pm[k]) if m.get(k) is not None and pm.get(k) is not None else None
                     for k in ("capital", "npl", "fixed_asset")}
            rules = coop_rules(m, ind, ym, kind)
            orgs.append({"code": code, "name": display_name(rec["name"], kind), "metrics": m, "prev": pm,
                         "delta": delta, "rules": rules, "grade": risk_grade(rules, []),
                         "alerts": [r for r in rules if r.status in (WARN, CAUTION)]})
        return {"kind": kind, "label": KINDS[kind]["name"], "source": KINDS[kind]["source"], "ym": ym,
                "prev_ym": prev_ym, "orgs": orgs, "industry": ind}


def display_name(name: str, kind: str) -> str:
    """'정락' → '정락신협'(신협 응답은 조합 이름만 옴). 농협은 '남서울농협'처럼 이미 붙어 있음."""
    suffix = KINDS[kind]["suffix"]
    name = re.sub(r"\s+", " ", name or "").strip()
    return name if not suffix or name.endswith(suffix) else name + suffix


def matches(name: str, query: str) -> bool:
    q = normalize_name(query)
    return not q or q in normalize_name(name)
