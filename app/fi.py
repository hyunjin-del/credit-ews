"""서민금융기관 건전성 — 저축은행·신협·농협·새마을금고를 한 메뉴에서 같은 방식으로 봅니다.

업권마다 다른 건 숫자를 구하는 방법뿐입니다.
- 저축은행: 예금보험공사 API(savings.py, /savings)
- 신협·농협: 금융위원회 금융통계 API(coop.py, /fi/cu, /fi/agri)
- 새마을금고: 중앙회 정기공시 붙여 넣기(mg.py, /mg)
- 수협·산림조합: 자료 출처를 찾는 중
"""
import re
from datetime import date

from flask import Blueprint, abort, current_app, redirect, render_template, request, url_for

from .coop import KINDS, LABELS, CoopClient, CoopError, CoopService, matches

bp = Blueprint("fi", __name__)
SORTS = {"risk": "위험한 순", "npl": "고정이하여신 높은 순", "capital": "자기자본비율 낮은 순",
         "assets": "자산 큰 순", "name": "이름순"}
TABS = [  # (키, 이름, 주소 함수 이름, 인자)
    ("all", "전체", "fi.landing", {}),
    ("savings", "저축은행", "savings.bank_list", {}),
    ("cu", "신협", "fi.coop_list", {"kind": "cu"}),
    ("agri", "농협", "fi.coop_list", {"kind": "agri"}),
    ("mg", "새마을금고", "mg.mg_list", {}),
]
SECTORS = [  # 전체 화면 안내 카드
    {"key": "savings", "name": "저축은행", "how": "예금보험공사 공시 자료를 자동으로 받아 옴(분기)",
     "rules": "BIS 비율·고정이하여신비율·연체율·수익성·유동성비율"},
    {"key": "cu", "name": "신협", "how": "금융위원회 금융통계를 자동으로 받아 옴(조합별)",
     "rules": "자기자본비율·고정이하여신비율·대손충당금 적립비율·수익성·고정자산비율"},
    {"key": "agri", "name": "농협(지역 농·축협)", "how": "금융위원회 금융통계를 자동으로 받아 옴(조합별)",
     "rules": "자기자본비율·고정이하여신비율·대손충당금 적립비율·수익성·고정자산비율"},
    {"key": "mg", "name": "새마을금고", "how": "중앙회 정기공시 화면을 복사해 붙여 넣으면 읽음(중앙회 사이트가 자동 접속을 막음)",
     "rules": "순자본비율·연체대출금비율·손실위험도가중여신비율·수익성·유동성비율 등"},
    {"key": None, "name": "수협·산림조합", "how": "공개 자료 출처를 찾는 중", "rules": "준비 중"},
]


def _service() -> CoopService | None:
    return current_app.extensions.get("coop_service")


def _error_if_unavailable() -> str | None:
    if current_app.config["DEMO_MODE"]:
        return "데모 모드에서는 상호금융 자료를 가져오지 않습니다(.env에 DART_API_KEY와 DATA_GO_KR_KEY를 넣으면 실제 자료)."
    svc = _service()
    if svc is None or svc.client is None:
        return "공공데이터포털 키(DATA_GO_KR_KEY)가 없어 상호금융 자료를 가져오지 못했습니다."
    return None


def _sort(orgs: list[dict], sort: str) -> None:
    big = float("inf")
    keys = {
        "risk": lambda o: (-o["grade"]["level"], -o["grade"]["score"], o["name"]),
        "npl": lambda o: (-(o["metrics"].get("npl") if o["metrics"].get("npl") is not None else -big), o["name"]),
        "capital": lambda o: (o["metrics"].get("capital") if o["metrics"].get("capital") is not None else big, o["name"]),
        "assets": lambda o: (-(o["metrics"].get("assets") or 0), o["name"]),
        "name": lambda o: o["name"],
    }
    orgs.sort(key=keys.get(sort, keys["risk"]))


@bp.get("/fi")
def landing():
    query = request.args.get("q", "").strip()[:40]
    results, errors = [], []
    if query:
        results, errors = _search_all(query)
    return render_template("fi_landing.html", sectors=SECTORS, query=query, results=results, errors=errors,
                           tab="all", tabs=TABS)


def _search_all(query: str) -> tuple[list[dict], list[str]]:
    """모든 업권에서 이름으로 찾기. 처음 한 번은 자료를 받느라 시간이 걸릴 수 있습니다."""
    from .mg import evaluate as mg_evaluate
    from .savings import KdicError, SavingsService, bank_overview  # noqa: F401
    results, errors = [], []
    svc_sb = current_app.extensions["service"].savings
    if svc_sb is not None and svc_sb.client is not None and not current_app.config["DEMO_MODE"]:
        try:
            recent = svc_sb.recent(date.today())
            if recent:
                for b in bank_overview(recent, "risk", query)["banks"]:
                    results.append({"sector": "저축은행", "name": b["name"], "grade": b["grade"],
                                    "endpoint": ("savings.bank_detail", {"fin_cd": b["code"]})})
        except KdicError as exc:
            errors.append(f"저축은행: {exc}")
    if _error_if_unavailable() is None:
        for kind in KINDS:
            try:
                ov = _service().overview(kind)
            except CoopError as exc:
                errors.append(f"{KINDS[kind]['name']}: {exc}")
                continue
            for o in ov["orgs"]:
                if matches(o["name"], query):
                    results.append({"sector": ov["label"], "name": o["name"], "grade": o["grade"],
                                    "endpoint": ("fi.coop_detail", {"kind": kind, "code": o["code"]})})
    for rec in current_app.extensions["mg_store"].latest_all():
        if matches(rec["data"]["name"], query):
            results.append({"sector": "새마을금고", "name": rec["data"]["name"], "grade": mg_evaluate(rec["data"])["grade"],
                            "endpoint": ("mg.mg_detail", {"rid": rec["id"]})})
    results.sort(key=lambda r: (-r["grade"]["level"], r["name"]))
    return results[:100], errors


@bp.get("/fi/<kind>")
def coop_list(kind: str):
    if kind not in KINDS:
        abort(404)
    sort = request.args.get("sort", "risk")
    sort = sort if sort in SORTS else "risk"
    query = request.args.get("q", "").strip()[:40]
    error = _error_if_unavailable()
    data = None
    if not error:
        try:
            data = _service().overview(kind)
        except CoopError as exc:
            error = str(exc)
    shown, counts = [], {}
    if data:
        counts = {label: sum(1 for o in data["orgs"] if o["grade"]["label"] == label) for label in ("위험", "주의", "관심", "정상")}
        shown = [o for o in data["orgs"] if matches(o["name"], query)]
        _sort(shown, sort)
    return render_template("coop_list.html", kind=kind, label=KINDS[kind]["name"], data=data, shown=shown[:300],
                           total_shown=len(shown), counts=counts, error=error, sort=sort, sorts=SORTS, query=query,
                           tab=kind, tabs=TABS, labels=LABELS)


@bp.get("/fi/<kind>/<code>")
def coop_detail(kind: str, code: str):
    if kind not in KINDS or not re.fullmatch(r"[0-9A-Za-z]{1,20}", code):
        abort(404)
    error = _error_if_unavailable()
    if error:
        return render_template("error.html", message=error), 502
    try:
        data = _service().overview(kind)
    except CoopError as exc:
        return render_template("error.html", message=str(exc)), 502
    org = next((o for o in data["orgs"] if o["code"] == code), None)
    if org is None:
        abort(404)
    from .watchlist import note_grade
    note_grade(f"{kind}:{code}", org["grade"])
    rows = [{"key": k, "name": LABELS[k], "cur": org["metrics"].get(k), "prev": org["prev"].get(k),
             "median": (data["industry"].get(k) or {}).get("median")}
            for k in ("capital", "npl", "provision", "roa", "cost_income", "fixed_asset", "assets", "net_income")]
    from .jump import institution_targets
    targets = institution_targets(org["rules"], kind, [r["key"] for r in rows])
    return render_template("coop_detail.html", kind=kind, data=data, org=org, rows=rows, tab=kind, tabs=TABS,
                           targets=targets)


@bp.get("/fi/go/<path:key>")
def go(key: str):
    """관심 목록·경보 피드의 기관 이름을 누르면 그 기관 화면으로 보냅니다."""
    from .inst_watch import is_inst_key, link_for
    if not is_inst_key(key):
        abort(404)
    if key.startswith("mg:"):
        name = key[3:]
        rec = next((r for r in current_app.extensions["mg_store"].latest_all() if r["data"]["name"] == name), None)
        return redirect(url_for("mg.mg_detail", rid=rec["id"]) if rec else url_for("mg.mg_list"))
    endpoint, args = link_for(key)
    return redirect(url_for(endpoint, **args))


def init_app(app):
    key = app.config.get("DATA_GO_KR_KEY", "")
    client = app.config.get("COOP_CLIENT") or (CoopClient(key) if key and not app.config["DEMO_MODE"] else None)
    app.extensions["coop_service"] = CoopService(app.extensions["service"].db, client)
    app.register_blueprint(bp)

    @app.context_processor
    def _fi_tabs():
        return {"fi_tabs": TABS}
