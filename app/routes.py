"""어떤 주소로 들어오면 어떤 화면을 보여 줄지 정하는 파일입니다.

- /                 : 검색 화면
- /company/<코드>    : 기업 상세 화면 (재무 분석 + 공시 목록)
"""
from flask import Blueprint, current_app, render_template, request

from .risk_report import rate
from .charts import ratio_chart
from .dart_client import DartError, NoDataError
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
    return render_template("index.html", query=query, results=results, error=error)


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

    return render_template(
        "company.html",
        data=data,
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
    )
