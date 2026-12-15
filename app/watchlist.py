"""관심기업: 사람마다 별(★)을 눌러 모아 두는 회사 목록입니다.

- 저장: 회원 정보와 같은 DB(배포: Neon Postgres, 내 컴퓨터: SQLite)
- 사람 구분: 관리자는 'admin:아이디', 회원은 'member:아이디', 로그인이 꺼진 내 컴퓨터는 'local'
- 위험 등급: 누군가 기업 화면을 열 때마다 그 회사의 최신 등급을 저장해 두고,
  등급이 바뀌면 바로 전 등급도 남겨 목록에서 변화(예: 관심 → 주의)를 보여 줍니다.
  관심기업 목록을 열 때는 DART를 부르지 않아 빠릅니다.
"""
from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, url_for

from .auth import current_user, is_admin, safe_next
from .user_store import UserStore, UserStoreError, now_text

MAX_ITEMS = 200  # 한 사람이 담을 수 있는 최대 회사 수
SORTS = {"recent": "최근 추가순", "name": "이름순(가나다)", "risk": "위험 등급 높은 순"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS watchlist (
    owner            TEXT NOT NULL,
    corp_code        TEXT NOT NULL,
    corp_name        TEXT NOT NULL,
    stock_code       TEXT,
    added_at         TEXT NOT NULL,
    grade_label      TEXT,
    grade_level      INTEGER,
    grade_checked_at TEXT,
    prev_grade_label TEXT,
    prev_grade_level INTEGER,
    grade_changed_at TEXT,
    PRIMARY KEY (owner, corp_code)
)
"""


class WatchStore:
    def __init__(self, user_store: UserStore):
        self.users = user_store
        self._ready = False

    def _run(self, sql, params=()):
        if not self._ready:
            self.users._run(SCHEMA)
            self._ready = True
        return self.users._run(sql, params)

    # ---------- 읽기 ----------
    def codes(self, owner: str) -> set[str]:
        rows, _ = self._run("SELECT corp_code FROM watchlist WHERE owner = %s", (owner,))
        return {r["corp_code"] for r in rows}

    def all_corps(self) -> list[dict]:
        """누군가의 관심기업에 담긴 회사 전부(같은 회사는 한 번만). 모니터링 대상."""
        rows, _ = self._run("SELECT corp_code, MIN(corp_name) AS corp_name FROM watchlist GROUP BY corp_code "
                            "ORDER BY corp_code")
        return rows

    def count(self, owner: str) -> int:
        rows, _ = self._run("SELECT COUNT(*) AS n FROM watchlist WHERE owner = %s", (owner,))
        return int(rows[0]["n"])

    def items(self, owner: str, sort: str = "recent") -> list[dict]:
        rows, _ = self._run("SELECT * FROM watchlist WHERE owner = %s", (owner,))
        if sort == "name":
            rows.sort(key=lambda r: (r["corp_name"], r["corp_code"]))
        elif sort == "risk":  # 등급 높은 순, 등급을 아직 모르는 회사는 맨 뒤
            rows.sort(key=lambda r: (-int(r["grade_level"] or 0), r["corp_name"]))
        else:
            rows.sort(key=lambda r: (r["added_at"], r["corp_code"]), reverse=True)
        return rows

    # ---------- 쓰기 ----------
    def add(self, owner: str, corp: dict, grade: dict | None = None) -> bool:
        """추가했으면 True, 이미 있거나 한도를 넘었으면 False."""
        if corp["corp_code"] not in self.codes(owner) and self.count(owner) >= MAX_ITEMS:
            raise ValueError(f"관심기업은 한 사람당 {MAX_ITEMS}곳까지 담을 수 있습니다.")
        _, n = self._run(
            "INSERT INTO watchlist (owner, corp_code, corp_name, stock_code, added_at) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (owner, corp_code) DO NOTHING",
            (owner, corp["corp_code"], corp["corp_name"], corp.get("stock_code") or None, now_text()))
        if grade:
            self.record_grade(corp["corp_code"], grade)
        return n == 1

    def remove(self, owner: str, corp_code: str) -> bool:
        _, n = self._run("DELETE FROM watchlist WHERE owner = %s AND corp_code = %s", (owner, corp_code))
        return n == 1

    def record_grade(self, corp_code: str, grade: dict) -> None:
        """기업 화면에서 계산한 최신 등급을 이 회사를 담은 모든 사람의 목록에 적어 둡니다."""
        now, label = now_text(), grade["label"]
        changed = "grade_label IS NOT NULL AND grade_label <> %s"  # 등급이 바뀐 줄이면 지금 등급을 '이전 등급'으로
        self._run(
            f"UPDATE watchlist SET "
            f"prev_grade_label = CASE WHEN {changed} THEN grade_label ELSE prev_grade_label END, "
            f"prev_grade_level = CASE WHEN {changed} THEN grade_level ELSE prev_grade_level END, "
            f"grade_changed_at = CASE WHEN {changed} THEN %s ELSE grade_changed_at END, "
            f"grade_label = %s, grade_level = %s, grade_checked_at = %s WHERE corp_code = %s",
            (label, label, label, now, label, grade["level"], now, corp_code))


# ---------------------------------------------------------------- 화면에서 쓰는 도우미
def owner_key() -> str | None:
    """관심기업 주인 이름. 관리자와 회원 아이디가 같아도 섞이지 않게 앞에 구분을 붙입니다."""
    user = current_user()
    if user:
        return f"{'admin' if is_admin() else 'member'}:{user}"
    if not current_app.config["LOGIN_REQUIRED"]:
        return "local"
    return None


def _store() -> WatchStore:
    return current_app.extensions["watch_store"]


def watched_codes() -> set[str]:
    """지금 사람이 담은 회사 고유번호. 저장소 오류면 빈 집합(별은 비어 보이지만 화면은 뜸)."""
    if "watch_codes" not in g:  # 한 요청 안에서는 한 번만 DB를 읽습니다
        owner = owner_key()
        try:
            g.watch_codes = _store().codes(owner) if owner else set()
        except UserStoreError:
            g.watch_codes = set()
    return g.watch_codes


def note_grade(corp_code: str, grade: dict) -> None:
    """기업 화면을 열 때 부릅니다. 실패해도 화면에는 영향 없음."""
    try:
        _store().record_grade(corp_code, grade)
    except UserStoreError:
        pass


def _grade_if_cached(corp_code: str) -> dict | None:
    """기업 화면에서 별을 눌렀다면 방금 받은 자료가 저장돼 있어 등급을 바로 계산할 수 있습니다.
    검색 결과에서 누른 경우에는 DART를 새로 부르지 않도록 계산하지 않습니다(기업 화면을 열면 채워짐)."""
    if not (request.form.get("next") or "").startswith(f"/company/{corp_code}"):
        return None
    try:
        return current_app.extensions["service"].company_overview(corp_code)["grade"]
    except Exception:  # noqa: BLE001 - 등급이 없어도 담기는 그대로 진행
        return None


bp = Blueprint("watch", __name__)


@bp.route("/watchlist")
def watchlist():
    owner = owner_key()
    sort = request.args.get("sort", "recent")
    sort = sort if sort in SORTS else "recent"
    items, error = [], None
    try:
        items = _store().items(owner, sort)
    except UserStoreError as exc:
        error = str(exc)
    return render_template("watchlist.html", items=items, sort=sort, sorts=SORTS, error=error, max_items=MAX_ITEMS)


@bp.route("/watchlist/<corp_code>", methods=["POST"])
def toggle(corp_code: str):
    """별 누르기. action=add 또는 remove. 화면 새로고침 없이(fetch) 부르면 JSON으로 답합니다."""
    wants_json = request.headers.get("X-Requested-With") == "fetch"
    owner = owner_key()
    if not owner:
        abort(403)
    from . import inst_watch
    inst = inst_watch.is_inst_key(corp_code)  # 저축은행·신협·농협·새마을금고('업권:코드')
    if not inst and not (corp_code.isdigit() and len(corp_code) == 8):
        abort(400)
    action = request.form.get("action")
    if action not in ("add", "remove"):
        abort(400)
    store = _store()
    message, ok = "", True
    try:
        if action == "add" and inst:
            try:
                ev = inst_watch.evaluate(current_app._get_current_object(), corp_code)
            except inst_watch.InstError as exc:
                raise ValueError(f"관심 기관에 담지 못했습니다: {exc}") from exc
            store.add(owner, {"corp_code": corp_code, "corp_name": ev["name"], "stock_code": ev["sector_label"]},
                      ev["grade"])
            message = f"{ev['name']}을(를) 관심 목록에 담았습니다."
        elif action == "add":
            service = current_app.extensions["service"]
            service.ensure_corp_codes()
            corp = service.db.get_corp(corp_code)
            if corp is None:
                abort(404)
            store.add(owner, corp, _grade_if_cached(corp_code))
            message = f"{corp['corp_name']}을(를) 관심기업에 담았습니다."
        else:
            store.remove(owner, corp_code)
            message = "관심 목록에서 뺐습니다."
        codes = store.codes(owner)
        g.watch_codes = codes
        watched, count = corp_code in codes, len(codes)
    except ValueError as exc:
        ok, message = False, str(exc)
        watched, count = False, None
    except UserStoreError as exc:
        ok, message = False, f"관심기업을 저장하지 못했습니다: {exc}"
        watched, count = action == "remove", None
    if wants_json:
        return jsonify({"ok": ok, "watched": watched, "count": count, "message": message}), (200 if ok else 409)
    flash(message, "ok" if ok else "error")
    target = request.form.get("next")
    return redirect(safe_next(target) if target else url_for("watch.watchlist"))


def init_app(app):
    app.extensions["watch_store"] = WatchStore(app.extensions["user_store"])
    app.register_blueprint(bp)

    @app.context_processor
    def inject_watch():
        def count():  # 화면 왼쪽 메뉴의 숫자. 필요할 때만 DB를 읽습니다.
            return len(watched_codes())

        def is_watched(key):  # 기관 화면의 별
            return key in watched_codes()

        def watch_link(code):  # 관심 목록·경보 피드에서 누를 주소(회사면 기업 화면, 기관이면 그 기관 화면)
            from .inst_watch import is_inst_key
            if is_inst_key(code):
                return url_for("fi.go", key=code)
            return url_for("main.company", corp_code=code)
        return {"watch_count": count, "is_watched": is_watched, "watch_link": watch_link}
