"""로그인 기능입니다. 허용한 사람만 사이트를 볼 수 있게 합니다.

계정은 환경변수 SITE_USERS 에 적습니다(회원가입 기능은 없습니다).
    SITE_USERS=hyunjin:비밀번호1,friend:비밀번호2
- 쉼표(,)로 사람을 나누고, 콜론(:)으로 아이디와 비밀번호를 나눕니다.
- 비밀번호 자리에 해시값(scrypt:... 또는 pbkdf2:...)을 넣어도 됩니다.
  해시값은 `python -m app.auth` 로 만들 수 있습니다.

SITE_USERS가 있거나 Render 서버에서 돌 때는 로그인이 필수입니다.
(Render에서 SITE_USERS를 깜빡해도 사이트가 열려 버리지 않도록 '닫힌 상태'가 기본입니다.)
"""
import hmac
import time

from flask import (Blueprint, current_app, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

bp = Blueprint("auth", __name__)

MAX_FAILURES = 5            # 이 횟수만큼 틀리면
LOCK_SECONDS = 10 * 60      # 이 시간(10분) 동안 로그인을 막습니다
_HASH_PREFIXES = ("scrypt:", "pbkdf2:")
_DUMMY_HASH = generate_password_hash("dummy-password-for-timing")
_OPEN_ENDPOINTS = {"auth.login", "static"}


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


def verify(users: dict[str, str], username: str, password: str) -> bool:
    stored = users.get(username)
    if stored is None:
        check_password_hash(_DUMMY_HASH, password)  # 없는 아이디도 비슷한 시간이 걸리게
        return False
    return check_password(stored, password)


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


def current_user() -> str | None:
    user = session.get("user")
    if user and user in current_app.extensions["users"]:
        return user
    return None  # 계정이 지워졌으면 로그인도 풀립니다


def require_login():
    """모든 요청 전에 실행됩니다. 로그인이 필요한데 안 했으면 로그인 화면으로 보냅니다."""
    if not current_app.config["LOGIN_REQUIRED"] or request.endpoint in _OPEN_ENDPOINTS:
        return None
    if current_user():
        return None
    return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))


@bp.route("/login", methods=["GET", "POST"])
def login():
    users = current_app.extensions["users"]
    throttle = current_app.extensions["login_throttle"]
    next_url = safe_next(request.values.get("next"))
    if not current_app.config["LOGIN_REQUIRED"] or current_user():
        return redirect(next_url)

    error, status, username = None, 200, ""
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        keys = (f"user:{username}", f"ip:{request.remote_addr}")
        wait = throttle.locked_for(*keys)
        if wait:
            error, status = f"로그인을 여러 번 틀려서 잠시 막았습니다. 약 {wait // 60 + 1}분 뒤에 다시 해 주세요.", 429
        elif verify(users, username, password):
            throttle.reset(*keys)
            session.clear()
            session.permanent = True
            session["user"] = username
            return redirect(next_url)
        else:
            throttle.fail(*keys)
            error, status = "아이디 또는 비밀번호가 맞지 않습니다.", 401

    return render_template("login.html", error=error, username=username, next_url=next_url,
                           no_accounts=not users), status


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


def init_app(app):
    app.extensions["users"] = parse_users(app.config.get("SITE_USERS", ""))
    app.extensions["login_throttle"] = LoginThrottle()
    app.config["LOGIN_REQUIRED"] = bool(app.extensions["users"]) or bool(app.config.get("ON_RENDER"))
    app.before_request(require_login)
    app.register_blueprint(bp)

    @app.context_processor
    def inject_user():
        return {"current_user": current_user(), "login_required": app.config["LOGIN_REQUIRED"]}


if __name__ == "__main__":  # python -m app.auth : 비밀번호 해시값 만들기
    import getpass
    pw = getpass.getpass("해시로 바꿀 비밀번호(입력해도 화면에 안 보입니다): ")
    print("\nSITE_USERS의 비밀번호 자리에 아래 값을 넣으세요:\n" + generate_password_hash(pw))
