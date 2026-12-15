"""어떤 주소로 들어오면 어떤 화면을 보여 줄지 정하는 파일입니다.

- /                 : 검색 화면
- /company/<코드>    : 기업 상세 화면 (재무 분석 + 공시 목록)
- /backtest         : 위험 등급 백테스트(과거 검증) 결과
"""
from pathlib import Path

from flask import Blueprint, abort, current_app, render_template, request, send_file

from . import backtest, watchlist
from .risk_report import rate
from .charts import ratio_chart
from .dart_client import DartError, NoDataError, viewer_url
from .user_store import UserStoreError
from .financials import ITEM_LABELS, RATIO_LABELS, format_krw_eok, format_number

bp = Blueprint("main", __name__)


def _service():
    return current_app.extensions["service"]


@bp.app_context_processor
def inject_globals():
    """모든 화면에서 쓰는 값(데모 모드 여부, 숫자 표시 함수)."""
    return {
        "demo_mode": current_app.config["DEMO_MODE"],
        "repo_url": current_app.config.get("SITE_REPO_URL", ""),
        "fmt": format_number,
        "eok": format_krw_eok,
    }


@bp.route("/")
def index():
    query = request.args.get("q", "").strip()
    results, error = [], None
    if query:
        try:
            results = _service().search(query)
        except DartError as exc:
            error = f"회사 목록을 불러오지 못했습니다: {exc}"
    watched = watchlist.watched_codes() if results else set()
    return render_template("index.html", query=query, results=results, error=error, watched=watched,
                           proof=None if query else _backtest_proof())


def _backtest_proof() -> dict | None:
    """첫 화면 한 줄: 실제 백테스트 결과가 있으면 '부실 몇 곳 중 몇 곳을 미리 위험으로' (예시 결과는 쓰지 않음)."""
    result = backtest.current(current_app.config)
    if not result or result.get("example"):
        return None
    danger = backtest.grade_rate(result, "위험")
    events = result["summary"]["events"]
    return {"events": events, "danger": danger["events"]} if danger and events else None


@bp.route("/company/<corp_code>")
def company(corp_code: str):
    if not (corp_code.isdigit() and len(corp_code) == 8):
        return render_template("error.html", message="고유번호는 8자리 숫자여야 합니다."), 400
    try:
        data = _service().company_overview(corp_code)
    except NoDataError:
        return render_template("error.html", message="해당 회사를 찾을 수 없습니다."), 404
    except DartError as exc:
        return render_template("error.html", message=str(exc)), 502

    analysis = data["analysis"]
    years = [str(a["year"]) for a in analysis]

    def series(key):
        return [a["ratios"][key] for a in analysis]

    # (비율, 그래프 종류, 기준선 값, 기준선 설명)
    chart_specs = [
        ("debt_ratio", "line", 200, "200%"),
        ("interest_coverage", "line", 1, "1배 미만 = 이자도 못 냄"),
        ("operating_margin", "line", None, ""),
        ("operating_cash_flow", "bar", None, ""),
    ]
    charts = [
        ratio_chart(RATIO_LABELS[key][0], RATIO_LABELS[key][1], years, series(key), kind, ref, ref_label)
        for key, kind, ref, ref_label in chart_specs
    ] if analysis else []

    # 경보의 근거가 된 공시(접수번호) — 공시 목록에 '경보 관련' 표시를 붙입니다
    flagged = {e["rcept_no"] for r in data["rules"] for e in r.evidence if e.get("rcept_no")}

    # 동종업계 비교·거시경제 지표(코드 계산, 무료)와 기업리스크 보고서 요약
    from .report_routes import comparison_for, macro_now
    comparison, macro = comparison_for(data), macro_now()
    report_latest = report_running = None
    if not current_app.config["DEMO_MODE"]:
        try:
            store = current_app.extensions["report_store"]
            report_latest, report_running = store.latest_done(corp_code), store.running(corp_code)
        except UserStoreError:
            pass

    unlisted_panel = _unlisted_panel(corp_code, data)
    bt = backtest.current(current_app.config)
    watchlist.note_grade(corp_code, data["grade"])  # 관심기업 목록의 '최근 확인 등급'을 새로
    return render_template(
        "company.html",
        watched=corp_code in watchlist.watched_codes(),
        data=data,
        backtest=bt,
        grade_bt=backtest.grade_rate(bt, data["grade"]["label"]),
        flagged=flagged,
        analysis=analysis,
        ratio_labels=RATIO_LABELS,
        item_labels=ITEM_LABELS,
        charts=charts,
        comparison=comparison,
        macro=macro,
        report_latest=report_latest,
        report_running=report_running,
        rate=rate,
        unlisted=unlisted_panel,
    )


def _unlisted_panel(corp_code: str, data: dict) -> dict | None:
    """비상장사(F7) 안내 상자에 쓸 값. 상장사이거나 DART 재무 API로 재무가 나오면 None."""
    if data.get("fs_source") == "dart_api" or data["info"].get("corp_cls") in ("Y", "K", "N"):
        return None
    from .report_routes import can_manage
    from .unlisted import EST_COST_PER_REPORT, REPORTS_TO_EXTRACT
    panel = {"filings": [], "records": [], "running": False, "can_run": can_manage() and not current_app.config["DEMO_MODE"],
             "ai_ready": current_app.extensions.get("claude") is not None, "error": None,
             "estimate": EST_COST_PER_REPORT * REPORTS_TO_EXTRACT, "extracted": data.get("fs_source") == "audit_report"}
    if current_app.config["DEMO_MODE"]:
        return panel
    try:
        panel["filings"] = _service().audit_report_filings(corp_code)[:REPORTS_TO_EXTRACT]
    except DartError as exc:
        panel["error"] = f"감사보고서 목록을 불러오지 못했습니다: {exc}"
    try:
        store = current_app.extensions["extraction_store"]
        panel["records"] = store.for_corp(corp_code)
        panel["running"] = any(r["status"] == "running" for r in panel["records"])
    except UserStoreError:
        pass
    done = {r["rcept_no"] for r in panel["records"] if r["status"] == "done"}
    panel["todo"] = [f for f in panel["filings"] if f["rcept_no"] not in done]
    panel["last_failed"] = next((r for r in panel["records"] if r["status"] == "failed"), None)
    return panel


# ---------- 위험 등급 백테스트 ----------
@bp.route("/backtest")
def backtest_page():
    result = backtest.current(current_app.config)
    events, by_grade = [], []
    if result:
        events = sorted((r for r in result["rows"] if r["group"] == "event"),
                        key=lambda r: (r["cohort"], -r["level"], r["corp_name"]))
        for r in events:
            r["event_url"] = viewer_url(r["event_rcept_no"]) if r.get("event_rcept_no") else None
        base = result["summary"]["base_rate"]
        by_grade = [{**g, "lift": round(g["default_rate"] / base, 1) if g["default_rate"] is not None and base else None}
                    for g in result["summary"]["by_grade"]]
    top = max([g["default_rate"] or 0 for g in by_grade] or [0])
    return render_template("backtest.html", result=result, events=events, by_grade=by_grade, top=top,
                           keywords=backtest.OUTCOME_KEYWORDS, outcome=backtest.OUTCOME_LABEL)


@bp.route("/backtest/companies.csv")
def backtest_csv():
    if current_app.config["DEMO_MODE"]:
        abort(404)
    path = Path(current_app.config.get("BACKTEST_FILE") or backtest.RESULT_FILE).with_name(backtest.CSV_FILE.name)
    if not path.exists():
        abort(404)
    return send_file(path, mimetype="text/csv", as_attachment=True, download_name="backtest_companies.csv")
