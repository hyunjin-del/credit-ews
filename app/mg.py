"""새마을금고 건전성 진단 — 정기공시 붙여 넣기.

새마을금고중앙회 정기공시는 서버에서 프로그램으로 가져오는 요청을 막아 두었습니다(2026-12-15 시험: 400).
그래서 위장해서 긁어 오지 않고, 사람이 브라우저로 연 공시 화면을 전체 선택·복사해 붙여 넣으면
코드가 그 글에서 경영지표를 읽어 판정합니다(AI 없음, 비용 0). 붙여 넣은 결과는 저장해 두어 다시 볼 수 있습니다.

경보 기준(경영실태평가 금고 계량지표 등급기준에서 4등급 '취약' = 주의, 5등급 '위험' = 경고. 순자본비율·수익성은 아래 설명)
- M1 순자본비율: 최소 규제비율 4% 미만이면 경고 + 즉시 '위험', 6% 미만이면 주의
- M2 위험가중자산대비자기자본비율: 3% 미만 경고, 6% 미만 주의
- M3 연체대출금비율: 14% 초과 경고, 12% 초과 주의
- M4 손실위험도가중여신비율: 90% 초과 경고, 60% 초과 주의
- M5 수익성(총자산순이익률): 적자(0% 미만) 주의, -1% 미만 경고 — 저축은행 S4와 같은 기준
- M6 유동성비율: 자산 규모별(1,000억 이상 90/100%, 300억~1,000억 80/90%, 300억 미만 70/80%) 미만 경고/주의
- M7 경영실태평가 종합등급(공시에 적힌 값): 5등급 경고, 4등급 주의
- M8 금융사고·제재: 사고정리 현황이나 미시정 제재가 있으면 주의
"""
import json
import re
import uuid

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for

from .early_warning import CAUTION, OK, UNKNOWN, WARN, RuleResult, risk_grade
from .user_store import UserStore, now_text

MAX_TEXT = 400_000
SOURCE = "새마을금고중앙회 정기공시(사용자가 붙여 넣은 공시 화면)"
KFCC_URL = "https://www.kfcc.co.kr/gumgo/regulardisclosure.do"
# 공시 '경영지표' 표의 지표 이름 → 저장할 칸
METRICS = {
    "위험가중자산대비자기자본비율": "rwa_ratio",
    "순자본비율": "net_capital",
    "단순자기자본비율": "simple_capital",
    "손실위험도가중여신비율": "loss_weighted",
    "순고정이하여신비율": "net_npl",
    "연체대출금비율": "overdue",
    "유동성비율": "liquidity",
    "고정자산비율": "fixed_asset",
    "총자산순이익률": "roa",
    "총자산경비율": "expense",
    "수지비율": "cost_income",
}
LABELS = {v: k for k, v in METRICS.items()}
REQUIRED = ("net_capital", "overdue", "roa", "liquidity")
NUM = r"(-?[\d,]+(?:\.\d+)?)"


class ParseError(ValueError):
    pass


def _num(text: str | None) -> float | None:
    if text is None:
        return None
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None


def _section(text: str, start: str, end: str) -> str:
    i = text.find(start)
    if i < 0:
        return ""
    j = text.find(end, i + len(start))
    return text[i:j if j > 0 else i + 3000]


def parse_disclosure(text: str) -> dict:
    """붙여 넣은 정기공시 글에서 금고 이름·기준일·경영지표 등을 읽습니다. 못 읽으면 ParseError."""
    text = (text or "").replace("\r", "")
    if len(text) > MAX_TEXT:
        raise ParseError("글이 너무 깁니다. 공시 화면 하나만 복사해 붙여 넣어 주세요.")
    if "경영지표" not in text or "순자본비율" not in text:
        raise ParseError("새마을금고 정기공시 글이 아닌 것 같습니다. 공시 내용 화면(경영지표가 있는 화면)에서 "
                         "Ctrl+A → Ctrl+C로 복사해 붙여 넣어 주세요.")
    m = re.search(r"작성기준일은\s*결산기준일\s*\(\s*(\d{4})\s*년\s*(\d{1,2})\s*월", text)
    if not m:
        m = re.search(r"당기\s*\(\s*(\d{4})\s*년\s*(\d{1,2})\s*월\s*\)", text)
    if not m:
        raise ParseError("공시 기준일(예: 2026년 06월 30일)을 찾지 못했습니다.")
    base_ym = f"{m.group(1)}{int(m.group(2)):02d}"
    prev = re.search(r"경영지표.{0,400}?전기\s*\(\s*(\d{4})\s*년\s*(\d{1,2})\s*월\s*\)", text, re.S)
    prev_ym = f"{prev.group(1)}{int(prev.group(2)):02d}" if prev else None

    name = None
    nm = re.search(r"\n\s*([^\n\t]{1,40}?새마을금고)\s*\n\s*공시 담당자", text)
    if nm:
        name = nm.group(1).strip()
    if not name:
        nm = re.search(r"평가기관\s+평가기준일\s+종합등급\s*\n\s*([^\t\n]+?)\s+\d{8}", text)
        name = nm.group(1).strip() if nm else None
    if not name:
        raise ParseError("금고 이름을 찾지 못했습니다. 공시 화면 전체(Ctrl+A)를 복사했는지 확인해 주세요.")
    if not name.endswith("새마을금고"):
        name += "새마을금고"

    block = _section(text, "경영지표", "리스크 및 내부통제") or text
    metrics = {}
    for label, key in METRICS.items():
        mm = re.search(rf"(?<![가-힣]){label}\s+{NUM}\s+{NUM}(?:\s+{NUM})?", block)
        if mm:
            metrics[key] = {"cur": _num(mm.group(1)), "prev": _num(mm.group(2))}
    missing = [LABELS[k] for k in REQUIRED if k not in metrics]
    if missing:
        raise ParseError(f"경영지표에서 {', '.join(missing)}을(를) 찾지 못했습니다. 공시 화면 전체를 복사했는지 확인해 주세요.")

    def bs_amount(label):  # 재무상태표 요약: 당기 금액, 구성비, 전기 금액, 구성비, 증감
        mm = re.search(rf"\n\s*{label}\s+{NUM}\s+{NUM}\s+{NUM}", text)
        return {"cur": _num(mm.group(1)), "prev": _num(mm.group(3))} if mm else None

    def pl_amount(label):  # 손익계산서 요약: 당기, 전기(전년 같은 때), 증감
        mm = re.search(rf"\n\s*{label}\s+{NUM}\s+{NUM}", text)
        return {"cur": _num(mm.group(1)), "prev": _num(mm.group(2))} if mm else None

    assets = bs_amount("자산총계")
    net_income = pl_amount(r"Ⅸ\.\s*당기순이익\(당기순손실\)") or pl_amount("당기순이익")
    npl = re.search(rf"\n\s*고정이하여신\s+{NUM}\s+{NUM}\s+{NUM}\s+{NUM}", text)
    npl_ratio = {"cur": _num(npl.group(2)), "prev": _num(npl.group(4))} if npl else None

    rating = re.search(r"평가기관\s+평가기준일\s+종합등급\s*\n\s*[^\n]*?\s(\d{8})\s+([1-5])\b", text)
    accidents = _section(text, "사고정리 현황", "경영실태평가")
    accident_rows = [] if "해당사항 없음" in accidents else \
        [re.sub(r"\s+", " ", m.group(0)).strip() for m in re.finditer(r"(?m)^\s*(?:19|20)\d{2}[\t ].+$", accidents)][:5]
    audit = _section(text, "감사(검사)", "기타사항")
    sanctions = []
    for mm in re.finditer(r"(?m)^\s*제재사항[\t ]+(?![:-])(.+)$", audit):  # 표의 줄만(아래 '- 제재사항 : …' 설명 줄 제외)
        cells = [c.strip() for c in re.split(r"\t| {2,}", mm.group(1))]
        sanctions += [c for c in cells if c and c not in ("-", "해당사항 없음")]
    office = re.search(r"사무소명\s+주소\s+전화번호[^\n]*\n\s*[^\t\n]+\t([^\t\n]+)", text)

    return {
        "name": name, "base_ym": base_ym, "prev_ym": prev_ym, "metrics": metrics,
        "assets": assets, "net_income": net_income, "npl_ratio": npl_ratio,
        "rating": {"date": rating.group(1), "grade": int(rating.group(2))} if rating else None,
        "accidents": accident_rows, "sanctions": sanctions[:5],
        "address": office.group(1).strip() if office else None,
    }


# ---------------------------------------------------------------- 규칙
RULE_DEFS = [
    ("M1", "순자본비율", "경고+즉시 '위험': 최소 규제비율 4% 미만 · 주의: 6% 미만"),
    ("M2", "위험가중자산대비자기자본비율", "경고: 3% 미만(경영실태평가 5등급) · 주의: 6% 미만(4등급)"),
    ("M3", "연체대출금비율", "경고: 14% 초과(5등급) · 주의: 12% 초과(4등급)"),
    ("M4", "손실위험도가중여신비율", "경고: 90% 초과(5등급) · 주의: 60% 초과(4등급)"),
    ("M5", "수익성(총자산순이익률)", "주의: 적자(0% 미만) · 경고: -1% 미만"),
    ("M6", "유동성비율", "자산 1,000억 이상 90%/100%, 300억~1,000억 80%/90%, 300억 미만 70%/80% 미만이면 경고/주의"),
    ("M7", "경영실태평가 종합등급", "경고: 5등급 · 주의: 4등급(공시에 적힌 등급)"),
    ("M8", "금융사고·제재", "주의: 사고정리 현황 또는 감사 제재사항이 있음"),
]


def _ym_text(ym: str | None) -> str:
    return f"{ym[:4]}년 {int(ym[4:])}월말" if ym else "—"


def mg_rules(d: dict) -> list[RuleResult]:
    period = _ym_text(d["base_ym"])
    ev = [{"label": f"{d['name']} 정기공시 {period}", "url": KFCC_URL}]
    defs = {rid: (title, crit) for rid, title, crit in RULE_DEFS}
    met = d["metrics"]
    rules = []

    def make(rid):
        title, crit = defs[rid]
        r = RuleResult(rid, "건전성", title, crit)
        r.evidence = list(ev)
        return r

    def cur(key):
        return (met.get(key) or {}).get("cur")

    def fmt(v):
        return "—" if v is None else f"{v:,.2f}%"

    def prev_text(key):
        p = (met.get(key) or {}).get("prev")
        return f" (직전 {fmt(p)})" if p is not None else ""

    def by_level(rid, key, warn, caution, higher_bad, note=""):
        r = make(rid)
        x = cur(key)
        if x is None:
            r.status, r.detail = UNKNOWN, f"{defs[rid][0]} 자료 없음"
        else:
            bad_w = x > warn if higher_bad else x < warn
            bad_c = x > caution if higher_bad else x < caution
            r.status = WARN if bad_w else CAUTION if bad_c else OK
            r.detail = f"{period} {fmt(x)}{prev_text(key)}{note}"
        rules.append(r)
        return r

    r = make("M1")
    x = cur("net_capital")
    if x is None:
        r.status, r.detail = UNKNOWN, "순자본비율 자료 없음"
    elif x < 4:
        r.status, r.immediate_danger = WARN, True
        r.detail = f"{period} {fmt(x)}{prev_text('net_capital')} — 최소 규제비율 4% 미만"
    elif x < 6:
        r.status, r.detail = CAUTION, f"{period} {fmt(x)}{prev_text('net_capital')} — 규제비율 4%까지 여유 2%p 미만"
    else:
        r.status, r.detail = OK, f"{period} {fmt(x)}{prev_text('net_capital')} (최소 규제비율 4%)"
    rules.append(r)

    by_level("M2", "rwa_ratio", 3, 6, higher_bad=False)
    by_level("M3", "overdue", 14, 12, higher_bad=True)
    by_level("M4", "loss_weighted", 90, 60, higher_bad=True)

    r = make("M5")
    roa = cur("roa")
    ni = (d.get("net_income") or {}).get("cur")
    ni_text = f", 당기순이익 {ni:,.0f}백만원" if ni is not None else ""
    if roa is None:
        r.status, r.detail = UNKNOWN, "총자산순이익률 자료 없음"
    else:
        r.status = WARN if roa < -1 else CAUTION if roa < 0 else OK
        r.detail = f"{period} {fmt(roa)}{prev_text('roa')}{ni_text}"
    rules.append(r)

    assets = (d.get("assets") or {}).get("cur")  # 백만원
    if assets is None or assets >= 100_000:
        w, c, size = 90, 100, "자산 1,000억 원 이상" if assets is not None else "자산 규모 모름 → 1,000억 이상 기준"
    elif assets >= 30_000:
        w, c, size = 80, 90, "자산 300억~1,000억 원"
    else:
        w, c, size = 70, 80, "자산 300억 원 미만"
    by_level("M6", "liquidity", w, c, higher_bad=False, note=f" — {size}: {w}% 미만 경고, {c}% 미만 주의")

    r = make("M7")
    rating = d.get("rating")
    if not rating:
        r.status, r.detail = UNKNOWN, "공시에서 경영실태평가 등급을 찾지 못함"
    else:
        g = rating["grade"]
        r.status = WARN if g >= 5 else CAUTION if g == 4 else OK
        r.detail = f"종합 {g}등급 (평가기준일 {rating['date'][:4]}.{rating['date'][4:6]}.{rating['date'][6:]}, 1등급 우수 ~ 5등급 위험)"
    rules.append(r)

    r = make("M8")
    issues = [f"사고: {a}" for a in d.get("accidents") or []] + [f"제재: {s}" for s in d.get("sanctions") or []]
    if issues:
        r.status, r.detail = CAUTION, " / ".join(issues)[:300]
    else:
        r.status, r.detail = OK, "사고정리 현황·감사 제재사항 해당 없음"
    rules.append(r)
    return rules


def evaluate(d: dict) -> dict:
    rules = mg_rules(d)
    return {"rules": rules, "grade": risk_grade(rules, []), "alerts": [r for r in rules if r.status in (WARN, CAUTION)]}


# ---------------------------------------------------------------- 저장
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS mg_disclosures (
        id          TEXT PRIMARY KEY,
        gmgo_name   TEXT NOT NULL,
        base_ym     TEXT NOT NULL,
        data_json   TEXT NOT NULL,
        created_by  TEXT,
        created_at  TEXT NOT NULL
    )""",
]


class MgStore:
    def __init__(self, user_store: UserStore):
        self.users, self._ready = user_store, False

    def _run(self, sql, params=()):
        if not self._ready:
            for statement in SCHEMA:
                self.users._run(statement)
            self._ready = True
        return self.users._run(sql, params)

    @staticmethod
    def _load(row: dict) -> dict:
        row = dict(row)
        row["data"] = json.loads(row.pop("data_json"))
        return row

    def save(self, data: dict, created_by: str | None) -> str:
        """같은 금고·같은 기준일은 새로 붙여 넣은 것으로 바꿉니다."""
        rows, _ = self._run("SELECT id FROM mg_disclosures WHERE gmgo_name = %s AND base_ym = %s",
                            (data["name"], data["base_ym"]))
        payload = json.dumps(data, ensure_ascii=False)
        if rows:
            rid = rows[0]["id"]
            self._run("UPDATE mg_disclosures SET data_json = %s, created_by = %s, created_at = %s WHERE id = %s",
                      (payload, created_by, now_text(), rid))
            return rid
        rid = uuid.uuid4().hex
        self._run("INSERT INTO mg_disclosures (id, gmgo_name, base_ym, data_json, created_by, created_at) "
                  "VALUES (%s,%s,%s,%s,%s,%s)", (rid, data["name"], data["base_ym"], payload, created_by, now_text()))
        return rid

    def get(self, rid: str) -> dict | None:
        rows, _ = self._run("SELECT * FROM mg_disclosures WHERE id = %s", (rid,))
        return self._load(rows[0]) if rows else None

    def history(self, name: str) -> list[dict]:
        rows, _ = self._run("SELECT * FROM mg_disclosures WHERE gmgo_name = %s ORDER BY base_ym DESC", (name,))
        return [self._load(r) for r in rows]

    def latest_all(self) -> list[dict]:
        """금고마다 가장 최근 기준일 공시 하나."""
        rows, _ = self._run("SELECT * FROM mg_disclosures ORDER BY gmgo_name, base_ym DESC")
        seen, out = set(), []
        for r in rows:
            if r["gmgo_name"] not in seen:
                seen.add(r["gmgo_name"])
                out.append(self._load(r))
        return out

    def delete(self, rid: str) -> None:
        self._run("DELETE FROM mg_disclosures WHERE id = %s", (rid,))


# ---------------------------------------------------------------- 화면
bp = Blueprint("mg", __name__)
SORTS = {"risk": "위험한 순", "name": "이름순", "recent": "최근 기준일 순"}


def _store() -> MgStore:
    return current_app.extensions["mg_store"]


def _who() -> str | None:
    from .auth import current_user
    return current_user() or ("local" if not current_app.config["LOGIN_REQUIRED"] else None)


@bp.route("/mg", methods=["GET", "POST"])
def mg_list():
    from .report_routes import can_manage
    error, text = None, ""
    if request.method == "POST":
        text = request.form.get("text", "")
        try:
            data = parse_disclosure(text)
        except ParseError as exc:
            error = str(exc)
        else:
            rid = _store().save(data, _who())
            return redirect(url_for("mg.mg_detail", rid=rid))
    sort = request.args.get("sort", "risk")
    sort = sort if sort in SORTS else "risk"
    items = []
    for rec in _store().latest_all():
        ev = evaluate(rec["data"])
        items.append({"id": rec["id"], "data": rec["data"], **ev})
    keys = {
        "risk": lambda i: (-i["grade"]["level"], -i["grade"]["score"], i["data"]["name"]),
        "name": lambda i: i["data"]["name"],
        "recent": lambda i: (-int(i["data"]["base_ym"]), i["data"]["name"]),
    }
    items.sort(key=keys[sort])
    return render_template("mg_list.html", items=items, error=error, text=text if error else "", sort=sort,
                           sorts=SORTS, kfcc_url=KFCC_URL, persistent=current_app.extensions["user_store"].persistent,
                           can_manage=can_manage()), (400 if error else 200)


@bp.get("/mg/<rid>")
def mg_detail(rid: str):
    if not re.fullmatch(r"[0-9a-f]{32}", rid):
        abort(404)
    rec = _store().get(rid)
    if rec is None:
        abort(404)
    from .report_routes import can_manage
    d = rec["data"]
    ev = evaluate(d)
    if history_is_latest(rec):
        from .watchlist import note_grade
        note_grade(f"mg:{d['name']}", ev["grade"])
    history = [{"id": h["id"], "base_ym": h["data"]["base_ym"], "grade": evaluate(h["data"])["grade"]}
               for h in _store().history(d["name"])]
    rows = [{"key": k, "name": LABELS[k], **v, "delta": (v["cur"] - v["prev"])
             if v.get("cur") is not None and v.get("prev") is not None else None}
            for k, v in d["metrics"].items()]
    from .jump import institution_targets
    targets = institution_targets(ev["rules"], "mg", [r["key"] for r in rows])
    return render_template("mg_detail.html", rec=rec, d=d, rules=ev["rules"], grade=ev["grade"], alerts=ev["alerts"],
                           rows=rows, targets=targets, history=history, kfcc_url=KFCC_URL, can_manage=can_manage(), ym_text=_ym_text)


def history_is_latest(rec: dict) -> bool:
    """이 기록이 그 금고의 가장 최근 기준일인지(옛 공시를 열었을 때 관심 목록 등급을 되돌리지 않게)."""
    latest = _store().history(rec["data"]["name"])
    return bool(latest) and latest[0]["id"] == rec["id"]


@bp.post("/mg/<rid>/delete")
def mg_delete(rid: str):
    from .report_routes import can_manage
    if not can_manage():
        abort(403)
    if not re.fullmatch(r"[0-9a-f]{32}", rid):
        abort(404)
    _store().delete(rid)
    flash("삭제했습니다.")
    return redirect(url_for("mg.mg_list"))


def init_app(app):
    app.extensions["mg_store"] = MgStore(app.extensions["user_store"])
    app.register_blueprint(bp)
