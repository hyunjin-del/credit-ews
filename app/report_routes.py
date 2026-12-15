"""기업리스크 보고서 화면·생성 요청과 데이터 관리 화면을 처리합니다.

- /company/<코드>/report          : 보고서 보기(관리자·회원). 관리자에게는 분석 모드 선택과 '보고서 생성' 버튼
- POST /company/<코드>/report     : 보고서 생성(관리자만). 검색·작성에 몇 분 걸리므로 뒤에서(스레드) 돌립니다
- /company/<코드>/report/<id>.md  : 마크다운으로 내려받기
- /admin/data                    : 데이터 관리(업종 정보 수집 상태, 거시경제 지표 연결 상태) — 관리자만
"""
import logging
import threading
from datetime import date

from flask import (Blueprint, Response, abort, current_app, flash, redirect, render_template, request,
                   url_for)

from . import backtest
from . import risk_report as rr
from .unlisted import ai_month_cost
from .auth import current_user, is_admin
from .dart_client import DartError, NoDataError
from .ksic import division_name
from .report_store import FAILED, MAX_OPINION, ReportStore
from .user_store import UserStoreError

bp = Blueprint("report", __name__)
log = logging.getLogger(__name__)


def _store() -> ReportStore:
    return current_app.extensions["report_store"]


def _client():
    return current_app.extensions.get("claude")


def can_manage() -> bool:
    """보고서 생성·데이터 관리를 할 수 있는 사람: 관리자(로그인이 꺼진 내 컴퓨터에서는 나 자신)."""
    return is_admin() or not current_app.config["LOGIN_REQUIRED"]


def data_signature(overview: dict, today: date) -> str:
    """보고서를 만든 시점의 자료 상태. 나중에 새 공시·재무자료가 나오면 달라집니다."""
    latest_filing = overview["filings"][0]["rcept_no"] if overview["filings"] else "-"
    latest_year = overview["analysis"][-1]["year"] if overview["analysis"] else "-"
    return f"{today.isoformat()}|{latest_filing}|{latest_year}"


def _same_data(signature_a: str | None, signature_b: str) -> bool:
    return bool(signature_a) and signature_a.split("|")[1:] == signature_b.split("|")[1:]


def _overview(corp_code: str):
    if not (corp_code.isdigit() and len(corp_code) == 8):
        abort(404)
    try:
        return current_app.extensions["service"].company_overview(corp_code)
    except NoDataError:
        abort(404)
    except DartError:
        abort(502)


def comparison_for(overview: dict) -> dict:
    """동종업계 비교. 실패해도 화면은 뜨도록 이유만 담아 돌려줍니다."""
    info = overview["info"]
    try:
        return current_app.extensions["industry"].comparison(info["corp_code"], info, overview["analysis"])
    except (DartError, UserStoreError) as exc:
        log.warning("동종업계 비교 실패: %s", exc)
        return {"status": "unavailable", "industry_name": division_name(info.get("induty_code")),
                "reason": f"동종업계 자료를 가져오지 못했습니다: {exc}"}


def macro_now() -> dict:
    return current_app.extensions["macro"].indicators()


def base_blocks(overview, comparison, macro, issues=None) -> list[rr.Block]:
    note = backtest.grade_note(backtest.current(current_app.config), overview["grade"]["label"])
    if note:
        overview = {**overview, "backtest_note": note}
    return rr.build_blocks(overview, comparison, macro, issues)


def _demo_record(overview: dict, comparison: dict, macro: dict) -> dict | None:
    from .demo_data import DEMO_ISSUES, DEMO_REPORTS
    corp = overview["info"]["corp_code"]
    if corp not in DEMO_REPORTS:
        return None
    blocks = [b.to_dict() for b in base_blocks(overview, comparison, macro, DEMO_ISSUES.get(corp, []))]
    report = rr.normalize_report(DEMO_REPORTS[corp])
    verification = rr.build_verification(rr.flat_sentences(report), {b["id"]: b for b in blocks}, None)
    return {"id": "demo", "corp_code": corp, "corp_name": overview["info"]["corp_name"], "mode": "demo",
            "status": "done", "created_by": "", "created_at": "예시", "finished_at": "예시",
            "data_as_of": "", "evidence": blocks, "report": report, "verification": verification,
            "research": {"queries": ["(데모: 검색하지 않음 — 가상 기사 예시)"], "issue_count": len(DEMO_ISSUES.get(corp, []))},
            "stages": [], "cost_usd": 0.0, "error": None}


def _view_model(record: dict) -> dict:
    """화면에 그리기 좋게 문장마다 검증 결과와 근거를 붙입니다."""
    # 예전 보고서의 '3 days ago' 같은 날짜도 화면에는 연도-월-일로 보이게
    evidence = [{**b, "lines": rr.normalize_issue_lines(b["lines"], record.get("created_at"))} if b["kind"] == "이슈"
                else b for b in record["evidence"]]
    blocks_by_id = {b["id"]: b for b in evidence}
    checks = {row["index"]: row for row in record["verification"]["sentences"]}
    sentences = rr.flat_sentences(record["report"])
    sections = {key: {"key": key, "title": title, "sentences": []} for key, title in rr.SECTIONS}
    ratings, used = [], []
    for s in sentences:
        item = {**s, "check": checks.get(s["index"], {})}
        if s["section"] == "ratings":
            ratings.append(item)
        else:
            sections[s["section"]]["sentences"].append(item)
        used += [e for e in s["evidence"] if e in blocks_by_id]
    rating_reason = {r["area"]: r["reason"] for r in record["report"].get("ratings", [])}
    for item in ratings:
        item["reason"] = rating_reason.get(item["area"], "")
    v = record["verification"]
    return {
        "sections": [sections[key] for key, _ in rr.SECTIONS],
        "ratings": ratings,
        "sources": [blocks_by_id[i] for i in dict.fromkeys(used)],
        "issues": [b for b in evidence if b["kind"] == "이슈" and b["id"] != "E-없음"],
        "sentence_rate": rr.rate(v["sentence_passed"], v["sentence_total"]),
        "number_rate": rr.rate(v["numbers_matched"], v["numbers_total"]),
        "panel_data": {"blocks": {i: blocks_by_id[i] for i in dict.fromkeys(used)},
                       "checks": {str(k): c for k, c in checks.items()},
                       "sentences": {str(s["index"]): s["evidence"] for s in sentences}},
    }


@bp.route("/company/<corp_code>/report")
def view(corp_code: str):
    return _render_report(corp_code, request.args.get("id"))


def _render_report(corp_code: str, report_id: str | None = None, standalone: bool = False, edit: bool = False):
    """보고서 화면. standalone=True는 보고서 목록에서 연 화면(생성 패널·작성 기록 없이 보고서만)."""
    overview = _overview(corp_code)
    today = date.today()
    comparison, macro = comparison_for(overview), macro_now()
    signature = data_signature(overview, today)
    demo = current_app.config["DEMO_MODE"]
    store, store_error = _store(), None
    record = running = None
    history, month_cost = [], 0.0
    try:
        if demo:
            record = _demo_record(overview, comparison, macro)
        else:
            record = store.get(report_id) if report_id else store.latest_done(corp_code)
            if record and (record["corp_code"] != corp_code or record["status"] != "done"):
                record = None
            if not standalone:
                running = store.running(corp_code)
                history = store.history(corp_code)
                if can_manage():
                    ym = today.strftime("%Y-%m")
                    month_cost = store.month_cost(ym) + ai_month_cost(current_app, ym)
    except UserStoreError:
        log.exception("보고서 조회 실패")
        store_error = "보고서 저장소에 연결하지 못했습니다. 잠시 뒤 다시 시도해 주세요."
    if standalone and not record:
        abort(404)

    has_report = bool(record and record.get("report"))
    estimates = rr.estimate(base_blocks(overview, comparison, macro), overview["info"]["corp_name"], today.isoformat())
    can_edit = bool(has_report and can_manage() and record.get("id") != "demo")
    return render_template(
        "report.html", info=overview["info"], grade=overview["grade"], comparison=comparison, macro=macro,
        record=record if has_report else None, view=_view_model(record) if has_report else None,
        running=running, history=history, standalone=standalone, can_edit=can_edit, editing=edit and can_edit,
        latest_failed=history[0] if history and history[0]["status"] == FAILED else None,
        store_error=store_error, demo=demo, can_generate=can_manage() and not demo and not standalone,
        api_ready=_client() is not None,
        persistent=store.persistent, modes=rr.MODES, default_mode=rr.DEFAULT_MODE, estimates=estimates, krw=rr.krw,
        model_labels=rr.MODEL_LABELS, month_cost=month_cost, budget=current_app.config["AI_MONTHLY_BUDGET_USD"],
        outdated=bool(has_report and record.get("id") != "demo" and not _same_data(record.get("data_as_of"), signature)),
        errors=overview["errors"], report_name=rr.REPORT_NAME, title=rr.report_title(overview["info"]["corp_name"]),
        max_opinion=MAX_OPINION, today=today.isoformat())


# ---------------------------------------------------------------- 보고서 목록·최종 의견·삭제
SORTS = {"recent": "최근 등록순", "oldest": "오래된 등록순", "name": "이름순(가나다)"}


@bp.route("/reports")
def report_list():
    sort = request.args.get("sort", "recent")
    if sort not in SORTS:
        sort = "recent"
    demo = current_app.config["DEMO_MODE"]
    items, store_error = [], None
    if demo:
        from .demo_data import CORPS, DEMO_REPORTS
        names = {c["corp_code"]: c["corp_name"] for c in CORPS}
        for i, corp in enumerate(DEMO_REPORTS):
            items.append({"id": "demo", "corp_code": corp, "corp_name": names.get(corp, corp), "created_at": "예시",
                          "mode": "demo", "order": i, "rate": 100, "ratings": DEMO_REPORTS[corp]["ratings"],
                          "has_opinion": False, "url": url_for("report.view", corp_code=corp)})
        if sort == "name":
            items.sort(key=lambda r: r["corp_name"])
        elif sort == "oldest":
            items.reverse()
    else:
        try:
            for r in _store().list_reports(sort):
                v = r.get("verification") or {}
                items.append({**r, "rate": rr.rate(v.get("sentence_passed", 0), v.get("sentence_total", 0)),
                              "ratings": (r.get("report") or {}).get("ratings", []),
                              "has_opinion": bool((r.get("final_opinion") or "").strip()),
                              "url": url_for("report.detail", report_id=r["id"])})
        except UserStoreError:
            log.exception("보고서 목록 조회 실패")
            store_error = "보고서 저장소에 연결하지 못했습니다. 잠시 뒤 다시 시도해 주세요."
    for item in items:
        item["title"] = rr.report_title(item["corp_name"])
    return render_template("report_list.html", items=items, sort=sort, sorts=SORTS, demo=demo,
                           store_error=store_error, modes=rr.MODES, can_manage=can_manage(), krw=rr.krw)


def _record_or_404(report_id: str) -> dict:
    try:
        record = _store().get(report_id)
    except UserStoreError:
        abort(503)
    if not record or record["status"] != "done":
        abort(404)
    return record


@bp.route("/reports/<report_id>")
def detail(report_id: str):
    if current_app.config["DEMO_MODE"]:
        abort(404)
    record = _record_or_404(report_id)
    return _render_report(record["corp_code"], report_id, standalone=True, edit=request.args.get("edit") == "1")


@bp.route("/reports/<report_id>/opinion", methods=["POST"])
def save_opinion(report_id: str):
    if not can_manage():
        abort(403)
    _record_or_404(report_id)
    text = request.form.get("final_opinion", "").replace("\r\n", "\n")
    if len(text) > MAX_OPINION:
        flash(f"최종 의견은 {MAX_OPINION:,}자까지 쓸 수 있습니다. 지금 {len(text):,}자입니다.", "error")
        return redirect(url_for("report.detail", report_id=report_id, edit=1) + "#opinion")
    try:
        _store().update_opinion(report_id, text, current_user() or "로컬")
    except UserStoreError:
        flash("저장하지 못했습니다. 잠시 뒤 다시 시도해 주세요.", "error")
        return redirect(url_for("report.detail", report_id=report_id, edit=1) + "#opinion")
    flash("최종 의견을 저장했습니다." if text.strip() else "최종 의견을 비웠습니다.", "ok")
    return redirect(url_for("report.detail", report_id=report_id) + "#opinion")


@bp.route("/reports/<report_id>/delete", methods=["POST"])
def delete_report(report_id: str):
    if not can_manage():
        abort(403)
    record = _record_or_404(report_id)
    try:
        _store().delete(report_id)
    except UserStoreError:
        flash("삭제하지 못했습니다. 잠시 뒤 다시 시도해 주세요.", "error")
        return redirect(url_for("report.detail", report_id=report_id))
    flash(f"'{rr.report_title(record['corp_name'])}'({record['finished_at']} 작성)를 삭제했습니다.", "ok")
    return redirect(url_for("report.report_list"))


@bp.route("/company/<corp_code>/report", methods=["POST"])
def generate(corp_code: str):
    if not can_manage():
        abort(403)
    back = redirect(url_for("report.view", corp_code=corp_code))
    client = _client()
    if current_app.config["DEMO_MODE"]:
        flash("데모 모드에서는 보고서를 새로 만들지 않습니다(예시 보고서만 표시).", "error")
        return back
    if client is None:
        flash("Claude API 키(ANTHROPIC_API_KEY)가 설정되지 않았습니다.", "error")
        return back
    mode = request.form.get("mode", rr.DEFAULT_MODE)
    if mode not in rr.MODES:
        abort(400)
    store = _store()
    if not store.persistent:
        flash("보고서를 저장할 DB(DATABASE_URL)가 없어 만들 수 없습니다. 만들어도 서버가 재시작되면 지워집니다.", "error")
        return back

    overview = _overview(corp_code)
    today = date.today()
    comparison, macro = comparison_for(overview), macro_now()
    blocks = base_blocks(overview, comparison, macro)
    info = overview["info"]
    estimate = rr.estimate(blocks, info["corp_name"], today.isoformat())[mode]
    budget = current_app.config["AI_MONTHLY_BUDGET_USD"]
    try:
        if store.running(corp_code):
            flash("이 회사의 보고서를 이미 작성하고 있습니다. 끝날 때까지 기다려 주세요.", "error")
            return back
        spent = store.month_cost(today.strftime("%Y-%m")) + ai_month_cost(current_app, today.strftime("%Y-%m"))
        if spent + estimate > budget:
            flash(f"이번 달 AI 예산(${budget:.2f})을 넘게 됩니다. 지금까지 ${spent:.2f} 사용, 이번 예상 ${estimate:.2f}. "
                  "AI_MONTHLY_BUDGET_USD 값을 올리면 더 쓸 수 있습니다.", "error")
            return back
        dicts = [b.to_dict() for b in blocks]
        report_id = store.start(corp_code, info["corp_name"], mode, current_user() or "로컬",
                                data_signature(overview, today), dicts)
    except UserStoreError:
        log.exception("보고서 시작 실패")
        flash("보고서 저장소에 연결하지 못했습니다. 잠시 뒤 다시 시도해 주세요.", "error")
        return back

    context = {"corp_name": info["corp_name"], "stock_code": info.get("stock_code"),
               "industry_name": comparison.get("group_label") or division_name(info.get("induty_code")),
               "as_of": today.isoformat(), "base_blocks": dicts}
    args = (store, client, report_id, mode, context)
    if current_app.config.get("AI_SYNC"):  # 테스트에서는 바로 실행
        run_job(*args)
    else:
        threading.Thread(target=run_job, args=args, daemon=True, name=f"report-{report_id[:8]}").start()
    flash(f"{rr.MODES[mode]['label']} 모드로 {rr.REPORT_NAME} 작성을 시작했습니다. 이슈 검색까지 보통 2~5분 걸립니다.", "ok")
    return back


def run_job(store: ReportStore, client, report_id, mode, context):
    """뒤에서 실행: 이슈 검색 → 작성 → 검증 → 저장. 어떤 경우에도 상태를 '완료' 또는 '실패'로 남깁니다."""
    try:
        r = rr.run_report(client, mode, context)
        store.finish(report_id, r["report"], r["evidence"], r["verification"], r["research"], r["stages"],
                     r["cost_usd"])
    except rr.ReportRunError as exc:
        _safe_fail(store, report_id, str(exc), exc.stages)
    except Exception as exc:  # 예상 못 한 오류도 '작성 중'으로 남지 않게
        log.exception("보고서 작성 중 오류")
        _safe_fail(store, report_id, f"예상하지 못한 오류: {exc.__class__.__name__}", [])


def _safe_fail(store, report_id, message, stages):
    try:
        store.fail(report_id, message, stages, round(sum(s["cost_usd"] for s in stages), 4))
    except Exception:
        log.exception("보고서 실패 기록도 실패")


@bp.route("/company/<corp_code>/report/<report_id>.md")
def download(corp_code: str, report_id: str):
    if report_id == "demo" and current_app.config["DEMO_MODE"]:
        overview = _overview(corp_code)
        record = _demo_record(overview, comparison_for(overview), macro_now())
    else:
        try:
            record = _store().get(report_id)
        except UserStoreError:
            abort(503)
    if not record or record["corp_code"] != corp_code or not record.get("report"):
        abort(404)
    return Response(rr.to_markdown(record), mimetype="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="risk-report-{corp_code}.md"'})


# ---------------------------------------------------------------- 데이터 관리
@bp.route("/admin/data")
def data_admin():
    if not can_manage():
        abort(403)
    industry = current_app.extensions["industry"]
    try:
        status, store_error = industry.map_status(), None
    except UserStoreError:
        status, store_error = {"status": "unknown", "mapped": 0}, "저장소(DATABASE_URL)에 연결하지 못했습니다."
    listed = len(current_app.extensions["service"].db.listed_corps()) if not current_app.config["DEMO_MODE"] else 0
    return render_template("admin_data.html", status=status, listed=listed, store_error=store_error,
                           macro=macro_now(), demo=current_app.config["DEMO_MODE"],
                           persistent=current_app.extensions["data_store"].persistent)


@bp.route("/admin/data/industry-map", methods=["POST"])
def start_industry_map():
    if not can_manage():
        abort(403)
    back = redirect(url_for("report.data_admin"))
    if current_app.config["DEMO_MODE"]:
        flash("데모 모드에서는 가상 업종 자료를 쓰므로 수집할 필요가 없습니다.", "error")
        return back
    industry = current_app.extensions["industry"]
    try:
        if industry.map_status().get("status") == "running":
            flash("이미 업종 정보를 수집하고 있습니다.", "error")
            return back
    except UserStoreError:
        flash("저장소(DATABASE_URL)에 연결하지 못했습니다.", "error")
        return back
    if current_app.config.get("AI_SYNC"):
        industry.run_map_job(sleep=lambda _s: None)
    else:
        threading.Thread(target=industry.run_map_job, daemon=True, name="industry-map").start()
    flash("업종 정보 수집을 시작했습니다. 상장사 약 2,700곳을 확인하느라 10~20분 걸립니다. 이 화면을 열어 두세요.", "ok")
    return back


def init_app(app):
    from .claude_client import ClaudeClient
    from .data_store import DataStore
    from .industry import IndustryService
    from .macro import MacroService
    users = app.extensions["user_store"]
    app.extensions["report_store"] = ReportStore(users)
    app.extensions["data_store"] = DataStore(users)
    app.extensions["industry"] = IndustryService(app.extensions["service"], app.extensions["data_store"],
                                                 app.config["DEMO_MODE"])
    app.extensions["macro"] = MacroService(app.extensions["data_store"], app.config.get("ECOS_API_KEY", ""),
                                           app.config["DEMO_MODE"], app.config.get("ECOS_CLIENT"))
    key = app.config.get("ANTHROPIC_API_KEY", "")
    app.extensions["claude"] = app.config.get("AI_CLIENT") or (ClaudeClient(key) if key else None)
    app.register_blueprint(bp)
