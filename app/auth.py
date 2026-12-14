"""로그인·가입 신청·관리자 승인 기능입니다. 승인된 사람만 사이트를 볼 수 있게 합니다.

계정은 두 종류입니다.
1) 관리자: 환경변수 SITE_USERS 에 적은 계정. 가입 신청을 승인·거절할 수 있습니다.
       SITE_USERS=hyunjin:비밀번호1,friend:비밀번호2
   - 쉼표(,)로 사람을 나누고, 콜론(:)으로 아이디와 비밀번호를 나눕니다.
   - 비밀번호 자리에 해시값(scrypt:... 또는 pbkdf2:...)을 넣어도 됩니다(`python -m app.auth` 로 생성).
2) 회원: 사이트의 '가입 신청'으로 들어온 사람. 관리자가 승인해야 이용할 수 있습니다.
   비밀번호는 해시로만 저장합니다(원래 비밀번호는 어디에도 남지 않음).

SITE_USERS가 있거나 Render 서버에서 돌 때는 로그인이 필수입니다.
(Render에서 SITE_USERS를 깜빡해도 사이트가 열려 버리지 않도록 '닫힌 상태'가 기본입니다.)
"""
import hmac
import logging
import re
import secrets
import time

from flask import (Blueprint, abort, current_app, flash, g, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from .user_store import (APPROVED, PENDING, STATUS_LABELS, SUSPENDED, UserStore,
                         UserStoreError)

bp = Blueprint("auth", __name__)
log = logging.getLogger(__name__)

MAX_FAILURES = 5            # 이 횟수만큼 틀리면
LOCK_SECONDS = 10 * 60      # 이 시간(10분) 동안 로그인을 막습니다
SIGNUPS_PER_HOUR = 3        # 같은 접속 주소에서 1시간에 보낼 수 있는 가입 신청 수
_HASH_PREFIXES = ("scrypt:", "pbkdf2:")
_DUMMY_HASH = generate_password_hash("dummy-password-for-timing")
# 로그인 대신 비밀 토큰으로 확인하는 주소(매일 아침 자동 점검). 화면 폼이 아니라서 CSRF 확인도 하지 않습니다.
_TOKEN_ENDPOINTS = {"monitor.scheduled"}
_OPEN_ENDPOINTS = {"auth.login", "auth.signup", "static", *_TOKEN_ENDPOINTS}
USERNAME_RE = re.compile(r"^[a-z0-9_]{4,20}$")
STORE_DOWN = "회원 정보 저장소에 연결하지 못했습니다. 잠시 뒤 다시 시도해 주세요."


def parse_users(raw: str) -> dict[str, str]:
    """'id:pw,id2:pw2' 형식의 글자를 {아이디: 비밀번호} 로 바꿉니다. 잘못된 항목은 건너뜁니다."""
    users = {}
    for item in (raw or "").split(","):
        name, sep, secret = item.strip().partition(":")
        name, secret = name.strip(), secret.strip()
        if sep and name and secret:
            users[name] = secret
    return users


def check_password(stored: str, given: str) -> bool:
    if stored.startswith(_HASH_PREFIXES):
        return check_password_hash(stored, given)
    return hmac.compare_digest(stored.encode("utf-8"), given.encode("utf-8"))


class LoginThrottle:
    """같은 아이디나 같은 접속 주소에서 연속으로 틀리면 잠시 막습니다(비밀번호 무작위 대입 방지)."""

    def __init__(self, max_failures=MAX_FAILURES, lock_seconds=LOCK_SECONDS, clock=time.monotonic):
        self.max_failures, self.lock_seconds, self.clock = max_failures, lock_seconds, clock
        self._failures: dict[str, list[float]] = {}

    def _recent(self, key):
        cutoff = self.clock() - self.lock_seconds
        recent = [t for t in self._failures.get(key, []) if t > cutoff]
        self._failures[key] = recent
        return recent

    def locked_for(self, *keys) -> int:
        """막혀 있으면 남은 초, 아니면 0."""
        remaining = 0
        for key in keys:
            recent = self._recent(key)
            if len(recent) >= self.max_failures:
                remaining = max(remaining, int(recent[0] + self.lock_seconds - self.clock()) + 1)
        return remaining

    def fail(self, *keys):
        for key in keys:
            self._recent(key).append(self.clock())

    def reset(self, *keys):
        for key in keys:
            self._failures.pop(key, None)


def safe_next(target: str | None) -> str:
    """로그인 후 돌아갈 주소. 다른 사이트로 튀어 나가지 않게 이 사이트 안의 주소만 허용합니다."""
    if target and target.startswith("/") and not target.startswith(("//", "/\\")):
        return target
    return url_for("main.index")


def _admins() -> dict[str, str]:
    return current_app.extensions["users"]


def _store() -> UserStore:
    return current_app.extensions["user_store"]


def _is_admin_name(username: str) -> bool:
    return username.lower() in {name.lower() for name in _admins()}


# ---------- 지금 로그인한 사람 ----------
def _load_user():
    """(아이디, 관리자 여부). 요청마다 한 번만 확인합니다."""
    if "auth_user" in g:
        return g.auth_user
    user = session.get("user")
    result = (None, False)
    if user and not session.get("member") and user in _admins():
        result = (user, True)
    elif user and session.get("member"):
        try:
            row = _store().get(user)
        except UserStoreError:
            log.exception("회원 확인 실패")
            row = None
        if row and row["status"] == APPROVED:
            result = (user, False)  # 이용 중지·삭제되면 바로 로그인이 풀립니다
    g.auth_user = result
    return result


def current_user() -> str | None:
    return _load_user()[0]


def is_admin() -> bool:
    return _load_user()[1]


# ---------- 위조 요청 막기(CSRF) ----------
def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def _check_csrf():
    sent = request.form.get("csrf_token", "")
    saved = session.get("csrf", "")
    if not saved or not hmac.compare_digest(sent, saved):
        abort(400, "화면이 오래되어 요청을 처리하지 못했습니다. 새로고침한 뒤 다시 시도해 주세요.")


def before_each_request():
    """모든 요청 전에 실행됩니다."""
    if request.method == "POST" and request.endpoint not in _TOKEN_ENDPOINTS:
        _check_csrf()
    if not current_app.config["LOGIN_REQUIRED"] or request.endpoint in _OPEN_ENDPOINTS:
        return None
    if current_user():
        return None
    return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))


# ---------- 로그인 ----------
@bp.route("/login", methods=["GET", "POST"])
def login():
    throttle = current_app.extensions["login_throttle"]
    next_url = safe_next(request.values.get("next"))
    if not current_app.config["LOGIN_REQUIRED"] or current_user():
        return redirect(next_url)

    error, status, username = None, 200, ""
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        keys = (f"user:{username.lower()}", f"ip:{request.remote_addr}")
        wait = throttle.locked_for(*keys)
        if wait:
            error, status = f"로그인을 여러 번 틀려서 잠시 막았습니다. 약 {wait // 60 + 1}분 뒤에 다시 해 주세요.", 429
        else:
            outcome = _authenticate(username, password)
            if outcome in ("admin", "member"):
                throttle.reset(*keys)
                session.clear()
                session.permanent = True
                session["user"] = username if outcome == "admin" else username.lower()
                session["member"] = outcome == "member"
                return redirect(next_url)
            if outcome == "wrong":
                throttle.fail(*keys)
            error, status = {
                "wrong": ("아이디 또는 비밀번호가 맞지 않습니다.", 401),
                PENDING: ("가입 승인을 기다리는 중입니다. 관리자가 승인하면 이용할 수 있습니다.", 403),
                SUSPENDED: ("이용이 중지된 계정입니다. 관리자에게 문의해 주세요.", 403),
                "store_down": (STORE_DOWN, 503),
            }[outcome]

    return render_template("login.html", error=error, username=username, next_url=next_url,
                           no_accounts=not _admins()), status


def _authenticate(username: str, password: str) -> str:
    """'admin' | 'member' | 'wrong' | 'pending' | 'suspended' | 'store_down'"""
    admins = _admins()
    if username in admins:
        return "admin" if check_password(admins[username], password) else "wrong"
    try:
        row = _store().get(username.lower()) if username else None
    except UserStoreError:
        log.exception("로그인 중 회원 조회 실패")
        return "store_down"
    if row is None:
        check_password_hash(_DUMMY_HASH, password)  # 없는 아이디도 비슷한 시간이 걸리게
        return "wrong"
    if not check_password_hash(row["password_hash"], password):
        return "wrong"
    # 비밀번호가 맞을 때만 승인 상태를 알려 줍니다
    return "member" if row["status"] == APPROVED else row["status"]


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


# ---------- 가입 신청 ----------
def validate_signup(form) -> tuple[dict, list[str]]:
    data = {
        "username": form.get("username", "").strip().lower(),
        "name": form.get("name", "").strip(),
        "org": form.get("org", "").strip(),
        "purpose": form.get("purpose", "").strip(),
    }
    password, password2 = form.get("password", ""), form.get("password2", "")
    errors = []
    if not USERNAME_RE.match(data["username"]):
        errors.append("아이디는 영어 소문자·숫자·밑줄(_)로 4~20자여야 합니다.")
    elif _is_admin_name(data["username"]):
        errors.append("이미 사용 중인 아이디입니다.")
    if not 8 <= len(password) <= 128:
        errors.append("비밀번호는 8자 이상이어야 합니다.")
    elif password != password2:
        errors.append("비밀번호 확인이 일치하지 않습니다.")
    elif password.lower() == data["username"]:
        errors.append("비밀번호를 아이디와 다르게 정해 주세요.")
    if not 1 <= len(data["name"]) <= 30:
        errors.append("이름을 30자 이내로 입력해 주세요.")
    if len(data["org"]) > 50:
        errors.append("소속은 50자 이내로 입력해 주세요.")
    if not 1 <= len(data["purpose"]) <= 200:
        errors.append("이용 목적을 200자 이내로 입력해 주세요.")
    if form.get("agree") != "yes":
        errors.append("개인정보 수집·이용에 동의해야 신청할 수 있습니다.")
    data["password"] = password
    return data, errors


@bp.route("/signup", methods=["GET", "POST"])
def signup():
    if not current_app.config["LOGIN_REQUIRED"] or current_user():
        return redirect(url_for("main.index"))
    store = _store()
    if not store.persistent:
        return render_template("signup.html", closed=True, form={}, errors=[]), 503

    form, errors = {}, []
    if request.method == "POST":
        form, errors = validate_signup(request.form)
        throttle = current_app.extensions["signup_throttle"]
        ip_key = f"ip:{request.remote_addr}"
        if not errors and throttle.locked_for(ip_key):
            errors.append("가입 신청이 너무 많습니다. 1시간 뒤에 다시 시도해 주세요.")
        if not errors:
            try:
                created = store.create(form["username"], generate_password_hash(form["password"]),
                                       form["name"], form["org"], form["purpose"])
            except UserStoreError:
                log.exception("가입 신청 저장 실패")
                errors.append(STORE_DOWN)
            else:
                if created:
                    throttle.fail(ip_key)  # '실패' 기록을 가입 횟수 세기에 재사용
                    return render_template("signup_done.html", name=form["name"])
                errors.append("이미 사용 중인 아이디입니다.")
        form.pop("password", None)
    return render_template("signup.html", closed=False, form=form, errors=errors), (400 if errors else 200)


# ---------- 관리자: 가입 승인 ----------
ACTIONS = {
    # 동작: (바꿀 상태, 할 수 있는 현재 상태, 완료 메시지)
    "approve": (APPROVED, {PENDING}, "{name}({user}) 님의 가입을 승인했습니다."),
    "reject": (None, {PENDING}, "{name}({user}) 님의 신청을 거절하고 정보를 삭제했습니다."),
    "suspend": (SUSPENDED, {APPROVED}, "{name}({user}) 님의 이용을 중지했습니다."),
    "restore": (APPROVED, {SUSPENDED}, "{name}({user}) 님이 다시 이용할 수 있게 했습니다."),
    "delete": (None, {SUSPENDED}, "{name}({user}) 님의 계정을 삭제했습니다."),
}


@bp.route("/admin/users")
def admin_users():
    if not is_admin():
        abort(403)
    store = _store()
    try:
        groups = {status: store.list(status) for status in (PENDING, APPROVED, SUSPENDED)}
        error = None
    except UserStoreError:
        log.exception("회원 목록 조회 실패")
        groups, error = {PENDING: [], APPROVED: [], SUSPENDED: []}, STORE_DOWN
    return render_template("admin_users.html", groups=groups, labels=STATUS_LABELS, error=error,
                           persistent=store.persistent)


@bp.route("/admin/users/<username>/<action>", methods=["POST"])
def admin_action(username: str, action: str):
    if not is_admin():
        abort(403)
    if action not in ACTIONS:
        abort(404)
    new_status, allowed_from, message = ACTIONS[action]
    store = _store()
    try:
        row = store.get(username)
        if row is None or row["status"] not in allowed_from:
            flash("이미 처리되었거나 없는 신청입니다. 목록을 새로 확인해 주세요.", "error")
        else:
            if new_status:
                store.set_status(username, new_status, current_user())
            else:
                store.delete(username)
            flash(message.format(name=row["name"], user=username), "ok")
    except UserStoreError:
        log.exception("회원 상태 변경 실패")
        flash(STORE_DOWN, "error")
    return redirect(url_for("auth.admin_users"))


def init_app(app):
    app.extensions["users"] = parse_users(app.config.get("SITE_USERS", ""))
    app.extensions["user_store"] = app.config.get("USER_STORE") or UserStore.from_config(app.config)
    app.extensions["login_throttle"] = LoginThrottle()
    app.extensions["signup_throttle"] = LoginThrottle(max_failures=SIGNUPS_PER_HOUR, lock_seconds=3600)
    app.config["LOGIN_REQUIRED"] = bool(app.extensions["users"]) or bool(app.config.get("ON_RENDER"))
    app.before_request(before_each_request)
    app.register_blueprint(bp)

    @app.errorhandler(400)
    @app.errorhandler(403)
    def _plain_error(exc):
        messages = {400: "잘못된 요청입니다.", 403: "이 화면을 볼 권한이 없습니다."}
        custom = exc.description and exc.description != getattr(type(exc), "description", None)
        message = exc.description if exc.code == 400 and custom else messages[exc.code]
        return render_template("error.html", message=message), exc.code

    @app.context_processor
    def inject_user():
        values = {"current_user": current_user(), "is_admin": is_admin(),
                  "login_required": app.config["LOGIN_REQUIRED"], "csrf_token": csrf_token,
                  "pending_count": 0}
        if values["is_admin"]:
            try:
                values["pending_count"] = _store().count(PENDING)
            except UserStoreError:
                pass
        return values


if __name__ == "__main__":  # python -m app.auth : 비밀번호 해시값 만들기
    import getpass
    pw = getpass.getpass("해시로 바꿀 비밀번호(입력해도 화면에 안 보입니다): ")
    print("\nSITE_USERS의 비밀번호 자리에 아래 값을 넣으세요:\n" + generate_password_hash(pw))
