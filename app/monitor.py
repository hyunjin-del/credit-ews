"""관심기업 모니터링(F5): 관심기업을 매일 다시 점검해 '바뀐 것만' 경보 피드에 올립니다.

순서(한 번 점검할 때)
1) 누군가의 관심기업에 담긴 회사를 모두 모읍니다(같은 회사는 한 번만).
2) 회사마다 최신 공시를 받고, 지난 점검 뒤 새 정기보고서·감사보고서가 나왔으면 저장해 둔 재무제표·감사의견을 지우고 다시 받습니다.
3) 조기경보 규칙과 위험 등급을 다시 계산해 지난번 상태와 비교합니다.
   - 같은 경보는 한 번만 알립니다. 상태가 바뀔 때(신규·악화·완화·해소)와 위험 등급이 바뀔 때만 피드에 올립니다.
   - 경보가 그대로여도 그 경보의 근거 공시가 새로 생기면(예: 두 번째 소송 공시) '근거 공시 추가'로 알립니다.
   - 자료를 못 받아 '확인 불가'가 된 항목은 해소로 보지 않고 지난 상태를 그대로 둡니다.
   - 처음 점검하는 회사, 그리고 등급 규칙이 바뀐 뒤(early_warning.RULES_VERSION) 첫 점검은 기준 상태만 저장하고 알리지 않습니다.
4) 관심기업 목록의 '최근 확인한 위험 등급'도 함께 새로 적습니다.

언제 도나: 매일 아침 GitHub Actions(.github/workflows/monitor.yml)가 사이트의 /monitor/scheduled 를 부르거나,
관리자가 경보 피드 화면에서 '지금 점검'을 누를 때. AI는 쓰지 않아 비용이 들지 않습니다(DART 호출만).
"""
import hmac
import json
import logging
import threading
import time
import uuid

from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request,
                   url_for)

from .auth import is_admin
from .dart_client import DartError
from .early_warning import CAUTION, OK, RULES_VERSION, UNKNOWN, WARN
from .user_store import UserStore, UserStoreError, now_text
from . import inst_watch
from .inst_watch import InstError, is_inst_key
from .watchlist import owner_key, watched_codes

log = logging.getLogger(__name__)

RUNNING, DONE, FAILED = "running", "done", "failed"
STALE_SECONDS = 30 * 60
FATAL = ("020", "010", "011", "012", "901", "800", "network")  # 계속해도 소용없는 DART 오류 → 점검 중단
SEVERITY = {OK: 0, CAUTION: 1, WARN: 2}  # '확인 불가'는 없음(None)
REFRESH_WORDS = ("사업보고서", "반기보고서", "분기보고서", "감사보고서")  # 나오면 재무·감사의견을 다시 받음

KINDS = {  # 종류: (화면 이름, 색 구분)
    "grade_worse": ("등급 악화", "bad"),
    "grade_better": ("등급 개선", "good"),
    "new": ("신규 경보", "bad"),
    "worse": ("경보 악화", "bad"),
    "added": ("근거 공시 추가", "bad"),
    "eased": ("경보 완화", "good"),
    "cleared": ("경보 해소", "good"),
}

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS monitor_state (
        corp_code  TEXT PRIMARY KEY,
        corp_name  TEXT NOT NULL,
        state_json TEXT NOT NULL,
        checked_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS monitor_events (
        id            TEXT PRIMARY KEY,
        run_id        TEXT NOT NULL,
        corp_code     TEXT NOT NULL,
        corp_name     TEXT NOT NULL,
        kind          TEXT NOT NULL,
        rule_id       TEXT,
        title         TEXT NOT NULL,
        before_status TEXT,
        after_status  TEXT,
        detail        TEXT,
        filings_json  TEXT,
        created_at    TEXT NOT NULL,
        created_epoch DOUBLE PRECISION NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS monitor_runs (
        id            TEXT PRIMARY KEY,
        trigger_by    TEXT NOT NULL,
        started_at    TEXT NOT NULL,
        started_epoch DOUBLE PRECISION NOT NULL,
        finished_at   TEXT,
        status        TEXT NOT NULL,
        total         INTEGER NOT NULL DEFAULT 0,
        checked       INTEGER NOT NULL DEFAULT 0,
        events        INTEGER NOT NULL DEFAULT 0,
        errors_json   TEXT,
        error         TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS monitor_seen (
        owner      TEXT PRIMARY KEY,
        seen_epoch DOUBLE PRECISION NOT NULL
    )""",
]


class AlreadyRunning(Exception):
    pass


# ---------------------------------------------------------------- 상태 비교 (DB 없이 계산만)
def snapshot(overview: dict) -> dict:
    """비교에 쓸 현재 상태: 등급, 규칙별 판정·근거 공시 번호, 최근 12개월 공시 번호."""
    rules = {}
    for r in overview["rules"]:
        rules[r.rule_id] = {"status": r.status, "title": r.title, "category": r.category, "detail": r.detail,
                            "evidence": sorted({e["rcept_no"] for e in r.evidence if e.get("rcept_no")})}
    grade = overview["grade"]
    return {"grade": {"label": grade["label"], "level": grade["level"]}, "rules": rules,
            "filings": sorted(f["rcept_no"] for f in overview.get("filings", [])), "rules_version": RULES_VERSION}


def _rule_line(rule: dict) -> str:
    return f"[{rule['category']}] {rule['title']}"


def diff(prev: dict, cur: dict, overview: dict) -> list[dict]:
    """지난 상태(prev)와 지금(cur)을 비교해 알릴 변화만 돌려줍니다."""
    events = []
    old_g, new_g = prev["grade"], cur["grade"]
    if old_g["label"] != new_g["label"]:
        worse = new_g["level"] > old_g["level"]
        events.append({"kind": "grade_worse" if worse else "grade_better", "rule_id": None,
                       "title": f"위험 등급 {old_g['label']} → {new_g['label']}",
                       "before": old_g["label"], "after": new_g["label"],
                       "detail": " / ".join(overview["grade"].get("reasons", [])[:3]), "filings": []})

    evidence_links = {r.rule_id: r.evidence for r in overview["rules"]}
    for rid, now in cur["rules"].items():
        before = prev["rules"].get(rid)
        new_sev = SEVERITY.get(now["status"])
        old_sev = SEVERITY.get(before["status"]) if before else None
        if new_sev is None:  # 이번에 확인하지 못함 → 알리지 않음(지난 상태 유지)
            continue
        old_ev = set(before["evidence"]) if before else set()
        fresh = [e for e in evidence_links.get(rid, []) if e.get("rcept_no") and e["rcept_no"] not in old_ev]
        kind = None
        if new_sev > 0 and (old_sev is None or old_sev == 0):
            kind = "new"
        elif old_sev is not None and new_sev > old_sev:
            kind = "worse"
        elif old_sev is not None and 0 < new_sev < old_sev:
            kind = "eased"
        elif new_sev == 0 and old_sev:
            kind = "cleared"
        elif new_sev > 0 and new_sev == old_sev and fresh:
            kind = "added"
        if not kind:
            continue
        events.append({"kind": kind, "rule_id": rid, "title": _rule_line(now),
                       "before": before["status"] if before else UNKNOWN, "after": now["status"],
                       "detail": now["detail"],
                       "filings": [{"label": e["label"], "url": e.get("url")} for e in
                                   (fresh if kind in ("new", "worse", "added") else [])][:5]})
    return events


def merge(prev: dict | None, cur: dict) -> dict:
    """저장할 상태. 이번에 '확인 불가'인 규칙은 지난 판정을 그대로 둡니다(자료 오류를 해소로 오해하지 않게)."""
    if not prev or prev.get("rules_version") != cur.get("rules_version"):
        return cur
    rules = dict(cur["rules"])
    for rid, now in cur["rules"].items():
        if now["status"] == UNKNOWN and rid in prev["rules"]:
            rules[rid] = prev["rules"][rid]
    return {**cur, "rules": rules}


# ---------------------------------------------------------------- 저장소
class MonitorStore:
    def __init__(self, user_store: UserStore, clock=time.time):
        self.users = user_store
        self.clock = clock
        self._ready = False

    def _run(self, sql, params=()):
        if not self._ready:
            for statement in SCHEMA:
                self.users._run(statement)
            self._ready = True
        return self.users._run(sql, params)

    # 회사별 지난 상태
    def get_state(self, corp_code: str) -> dict | None:
        rows, _ = self._run("SELECT state_json FROM monitor_state WHERE corp_code = %s", (corp_code,))
        return json.loads(rows[0]["state_json"]) if rows else None

    def put_state(self, corp_code: str, corp_name: str, state: dict) -> None:
        self._run(
            "INSERT INTO monitor_state (corp_code, corp_name, state_json, checked_at) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (corp_code) DO UPDATE SET corp_name = EXCLUDED.corp_name, "
            "state_json = EXCLUDED.state_json, checked_at = EXCLUDED.checked_at",
            (corp_code, corp_name, json.dumps(state, ensure_ascii=False), now_text()))

    # 피드
    def add_events(self, run_id: str, corp_code: str, corp_name: str, events: list[dict]) -> None:
        for i, e in enumerate(events):
            self._run(
                "INSERT INTO monitor_events (id, run_id, corp_code, corp_name, kind, rule_id, title, before_status, "
                "after_status, detail, filings_json, created_at, created_epoch) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (uuid.uuid4().hex, run_id, corp_code, corp_name, e["kind"], e.get("rule_id"), e["title"],
                 e.get("before"), e.get("after"), e.get("detail"), json.dumps(e.get("filings", []), ensure_ascii=False),
                 now_text(), self.clock() + i * 1e-6))

    def events(self, codes: set[str] | None, limit: int = 300) -> list[dict]:
        rows, _ = self._run("SELECT * FROM monitor_events ORDER BY created_epoch DESC")
        out = []
        for r in rows:
            if codes is None or r["corp_code"] in codes:
                r = dict(r)
                r["filings"] = json.loads(r.pop("filings_json") or "[]")
                out.append(r)
                if len(out) >= limit:
                    break
        return out

    def seen_epoch(self, owner: str) -> float:
        rows, _ = self._run("SELECT seen_epoch FROM monitor_seen WHERE owner = %s", (owner,))
        return float(rows[0]["seen_epoch"]) if rows else 0.0

    def unseen_count(self, owner: str, codes: set[str]) -> int:
        if not codes:
            return 0
        rows, _ = self._run(
            "SELECT corp_code FROM monitor_events WHERE created_epoch > "
            "COALESCE((SELECT seen_epoch FROM monitor_seen WHERE owner = %s), 0)", (owner,))
        return sum(1 for r in rows if r["corp_code"] in codes)

    def mark_seen(self, owner: str) -> None:
        self._run("INSERT INTO monitor_seen (owner, seen_epoch) VALUES (%s, %s) "
                  "ON CONFLICT (owner) DO UPDATE SET seen_epoch = EXCLUDED.seen_epoch", (owner, self.clock()))

    # 점검 기록
    def start_run(self, trigger_by: str) -> str:
        self._run("UPDATE monitor_runs SET status = %s, finished_at = %s, error = %s "
                  "WHERE status = %s AND started_epoch < %s",
                  (FAILED, now_text(), "서버가 다시 시작되어 중단됨", RUNNING, self.clock() - STALE_SECONDS))
        rows, _ = self._run("SELECT id FROM monitor_runs WHERE status = %s", (RUNNING,))
        if rows:
            raise AlreadyRunning(rows[0]["id"])
        run_id = uuid.uuid4().hex[:12]
        self._run("INSERT INTO monitor_runs (id, trigger_by, started_at, started_epoch, status) VALUES (%s, %s, %s, %s, %s)",
                  (run_id, trigger_by, now_text(), self.clock(), RUNNING))
        return run_id

    def progress(self, run_id: str, total: int, checked: int, events: int) -> None:
        self._run("UPDATE monitor_runs SET total = %s, checked = %s, events = %s WHERE id = %s",
                  (total, checked, events, run_id))

    def finish_run(self, run_id: str, status: str, errors: list[str], error: str | None = None) -> None:
        self._run("UPDATE monitor_runs SET status = %s, finished_at = %s, errors_json = %s, error = %s WHERE id = %s",
                  (status, now_text(), json.dumps(errors[:50], ensure_ascii=False), error, run_id))

    def runs(self, limit: int = 10) -> list[dict]:
        rows, _ = self._run("SELECT * FROM monitor_runs ORDER BY started_epoch DESC")
        out = []
        for r in rows[:limit]:
            r = dict(r)
            r["errors"] = json.loads(r.pop("errors_json") or "[]")
            out.append(r)
        return out


# ---------------------------------------------------------------- 점검 실행
def check_company(service, store: MonitorStore, corp: dict, run_id: str) -> int:
    """회사 하나 점검. 올린 알림 수를 돌려줍니다. 자료 오류는 DartError로 올라갑니다."""
    code = corp["corp_code"]
    prev = store.get_state(code)
    service.db.cache_delete_prefix(f"filings:{code}:")  # 공시 목록은 늘 새로 받음(점검의 핵심)
    if prev:
        filings = service.filings(code)
        new_titles = [f["title"] for f in filings if f["rcept_no"] not in set(prev.get("filings", []))]
        if any(word in t for t in new_titles for word in REFRESH_WORDS):
            service.db.cache_delete_prefix(f"fs:{code}:")     # 새 보고서가 나왔으니 재무·감사의견을 다시 받음
            service.db.cache_delete_prefix(f"audit:{code}:")
    overview = service.company_overview(code)
    if overview["errors"]:  # 일부 자료를 못 받으면 비교하지 않음(잘못된 '해소' 알림 방지)
        raise DartError("partial", "; ".join(overview["errors"]))
    cur = snapshot(overview)
    # 처음 점검했거나 등급 규칙이 바뀐 뒤 첫 점검이면 기준만 새로 잡고 알리지 않음(규칙 변경을 회사 변화로 오해하지 않게)
    same_rules = bool(prev) and prev.get("rules_version") == RULES_VERSION
    events = diff(prev, cur, overview) if same_rules else []
    store.put_state(code, overview["info"].get("corp_name") or corp["corp_name"], merge(prev, cur))
    store.add_events(run_id, code, overview["info"].get("corp_name") or corp["corp_name"], events)
    current_app.extensions["watch_store"].record_grade(code, overview["grade"])
    return len(events)


def check_institution(app, store: MonitorStore, corp: dict, run_id: str) -> int:
    """저축은행·신협·농협·새마을금고 하나 점검. 자료는 분기·반기마다 바뀌어 새 자료가 나온 날에만 알림이 생깁니다."""
    key = corp["corp_code"]
    ev = inst_watch.evaluate(app, key)
    prev = store.get_state(key)
    cur = inst_watch.snapshot(ev)
    same_rules = bool(prev) and prev.get("rules_version") == cur["rules_version"]
    events = diff(prev, cur, inst_watch.overview_like(ev)) if same_rules else []
    if events and prev.get("ym") != cur["ym"]:
        period = f"{cur['ym'][:4]}년 {int(cur['ym'][4:])}월말"
        for e in events:
            detail = (e.get("detail") or "").removeprefix(period).strip()
            e["detail"] = f"{period} 자료 반영 · {detail}".strip(" ·")
    name = f"{ev['name']} ({ev['sector_label']})"
    store.put_state(key, name, merge(prev, cur))
    store.add_events(run_id, key, name, events)
    current_app.extensions["watch_store"].record_grade(key, ev["grade"])
    return len(events)


def run_job(app, run_id: str) -> None:
    """뒤에서 실행. 어떤 경우에도 점검 기록을 '완료' 또는 '실패'로 남깁니다."""
    with app.app_context():
        store = app.extensions["monitor_store"]
        service = app.extensions["service"]
        errors, checked, n_events = [], 0, 0
        try:
            corps = app.extensions["watch_store"].all_corps()
            store.progress(run_id, len(corps), 0, 0)
            for corp in corps:
                try:
                    if is_inst_key(corp["corp_code"]):
                        n_events += check_institution(app, store, corp, run_id)
                    else:
                        n_events += check_company(service, store, corp, run_id)
                    checked += 1
                except InstError as exc:
                    errors.append(f"{corp['corp_name']}: {exc}")
                except DartError as exc:
                    if exc.status in FATAL:
                        raise
                    errors.append(f"{corp['corp_name']}: {exc}")
                store.progress(run_id, len(corps), checked, n_events)
            store.finish_run(run_id, DONE, errors)
        except DartError as exc:
            log.warning("모니터링 중단: %s", exc)
            store.finish_run(run_id, FAILED, errors, f"DART 오류로 중단: {exc}")
        except Exception as exc:  # noqa: BLE001 - 기록을 남기는 것이 목적
            log.exception("모니터링 실패")
            store.finish_run(run_id, FAILED, errors, f"{exc.__class__.__name__}: {exc}")


def start(trigger_by: str) -> str:
    """점검 시작(이미 도는 중이면 AlreadyRunning). 테스트에서는 바로 실행합니다."""
    app = current_app._get_current_object()
    run_id = app.extensions["monitor_store"].start_run(trigger_by)
    if app.config.get("MONITOR_SYNC"):
        run_job(app, run_id)
    else:
        threading.Thread(target=run_job, args=(app, run_id), daemon=True).start()
    return run_id


# ---------------------------------------------------------------- 화면
bp = Blueprint("monitor", __name__)


def _store() -> MonitorStore:
    return current_app.extensions["monitor_store"]


@bp.route("/monitor")
def feed():
    owner = owner_key()
    show_all = bool(request.args.get("all")) and is_admin()
    codes = None if show_all else watched_codes()
    events, runs, error, seen = [], [], None, 0.0
    try:
        events = _store().events(codes)
        runs = _store().runs()
        seen = _store().seen_epoch(owner) if owner else 0.0
        if owner:
            _store().mark_seen(owner)
            g.monitor_unseen = 0  # 이 화면을 열었으니 왼쪽 메뉴 숫자는 0
    except UserStoreError as exc:
        error = str(exc)
    days = {}
    for e in events:
        e["unseen"] = e["created_epoch"] > seen
        days.setdefault(e["created_at"][:10], []).append(e)
    running = next((r for r in runs if r["status"] == RUNNING), None)
    return render_template("monitor.html", days=days, runs=runs, last=runs[0] if runs else None, running=running,
                           error=error, kinds=KINDS, show_all=show_all, n_watch=len(watched_codes()),
                           scheduled=bool(current_app.config.get("MONITOR_TOKEN")))


@bp.route("/monitor/run", methods=["POST"])
def run_now():
    if not (is_admin() or not current_app.config["LOGIN_REQUIRED"]):
        abort(403)
    try:
        start(f"관리자 {owner_key() or ''}".strip())
        flash("점검을 시작했습니다. 관심기업 수에 따라 몇 분 걸립니다. 잠시 뒤 새로고침하세요.", "ok")
    except AlreadyRunning:
        flash("이미 점검이 진행 중입니다.", "error")
    except UserStoreError as exc:
        flash(f"점검을 시작하지 못했습니다: {exc}", "error")
    return redirect(url_for("monitor.feed"))


@bp.route("/monitor/scheduled", methods=["POST"])
def scheduled():
    """GitHub Actions가 매일 아침 부르는 주소. Authorization: Bearer <MONITOR_TOKEN> 이 맞아야 합니다."""
    token = current_app.config.get("MONITOR_TOKEN") or ""
    sent = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not token:
        abort(404)
    if not hmac.compare_digest(sent, token):
        abort(403)
    try:
        run_id = start("자동(매일 아침)")
    except AlreadyRunning as exc:
        return jsonify({"status": "running", "run_id": str(exc)}), 200
    return jsonify({"status": "started", "run_id": run_id}), 202


def init_app(app):
    app.extensions["monitor_store"] = MonitorStore(app.extensions["user_store"])
    app.register_blueprint(bp)

    @app.context_processor
    def inject_monitor():
        def unseen():  # 왼쪽 메뉴 '경보 피드' 옆 숫자: 내 관심기업의 새 알림 수
            if "monitor_unseen" not in g:
                owner, codes = owner_key(), watched_codes()
                try:
                    g.monitor_unseen = _store().unseen_count(owner, codes) if owner and codes else 0
                except UserStoreError:
                    g.monitor_unseen = 0
            return g.monitor_unseen
        return {"monitor_unseen": unseen}
