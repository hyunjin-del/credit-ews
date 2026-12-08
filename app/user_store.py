"""가입 신청한 회원을 저장하는 곳입니다.

- 내 컴퓨터·Codespace: data/users.sqlite3 파일(SQLite)
- 배포 사이트(Render): DATABASE_URL 에 적은 Postgres(예: Neon 무료 DB)
  Render 무료 서버는 다시 시작할 때마다 파일이 지워지므로, 회원 정보는 바깥 DB에 둡니다.

두 곳 모두 같은 SQL을 씁니다(물음표 대신 %s 를 쓰고, SQLite에서는 자동으로 바꿔 줍니다).
"""
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))

PENDING, APPROVED, SUSPENDED = "pending", "approved", "suspended"
STATUS_LABELS = {PENDING: "승인 대기", APPROVED: "이용 중", SUSPENDED: "이용 중지"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS site_users (
    username      TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    name          TEXT NOT NULL,
    org           TEXT NOT NULL DEFAULT '',
    purpose       TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    decided_at    TEXT,
    decided_by    TEXT
)
"""


class UserStoreError(Exception):
    """회원 DB에 연결하지 못했거나 명령이 실패했을 때."""


def now_text() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M")


class SqliteBackend:
    persistent_default = True

    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)

    def run(self, sql: str, params=()):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.execute(sql.replace("%s", "?"), tuple(params))
            rows = [dict(r) for r in cur.fetchall()] if cur.description else []
            conn.commit()
            return rows, cur.rowcount
        finally:
            conn.close()


class PostgresBackend:
    persistent_default = True

    def __init__(self, url: str):
        try:
            import psycopg  # noqa: F401  (Render에서는 requirements.txt로 설치됨)
        except ImportError as exc:  # pragma: no cover
            raise UserStoreError("psycopg 패키지가 없습니다. pip install -r requirements.txt 를 실행하세요.") from exc
        self.url = url

    def run(self, sql: str, params=()):  # pragma: no cover - 실제 Postgres에서만 실행
        import psycopg
        from psycopg.rows import dict_row
        with psycopg.connect(self.url, row_factory=dict_row, connect_timeout=15) as conn:
            cur = conn.execute(sql, tuple(params))
            rows = cur.fetchall() if cur.description else []
            return rows, cur.rowcount


class UserStore:
    def __init__(self, backend, persistent: bool = True):
        self.backend = backend
        self.persistent = persistent  # False면 서버가 다시 시작될 때 지워지는 저장소
        self._ready = False

    @classmethod
    def from_config(cls, config) -> "UserStore":
        url = (config.get("DATABASE_URL") or "").strip()
        if url:
            return cls(PostgresBackend(url), persistent=True)
        # Render에서 바깥 DB 없이 파일에 저장하면 잠들 때마다 회원이 사라지므로 '임시 저장소'로 표시
        return cls(SqliteBackend(config["USERS_DB_PATH"]), persistent=not config.get("ON_RENDER"))

    def _run(self, sql, params=()):
        try:
            if not self._ready:
                self.backend.run(SCHEMA)
                self._ready = True
            return self.backend.run(sql, params)
        except UserStoreError:
            raise
        except Exception as exc:
            raise UserStoreError(f"회원 정보 저장소 오류: {exc.__class__.__name__}") from exc

    # ---------- 읽기 ----------
    def get(self, username: str) -> dict | None:
        rows, _ = self._run("SELECT * FROM site_users WHERE username = %s", (username,))
        return rows[0] if rows else None

    def list(self, status: str) -> list[dict]:
        rows, _ = self._run(
            "SELECT * FROM site_users WHERE status = %s ORDER BY created_at, username", (status,))
        return rows

    def count(self, status: str) -> int:
        rows, _ = self._run("SELECT COUNT(*) AS n FROM site_users WHERE status = %s", (status,))
        return int(rows[0]["n"])

    # ---------- 쓰기 ----------
    def create(self, username, password_hash, name, org="", purpose="") -> bool:
        """새 가입 신청. 이미 있는 아이디면 False."""
        _, n = self._run(
            "INSERT INTO site_users (username, password_hash, name, org, purpose, status, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (username) DO NOTHING",
            (username, password_hash, name, org, purpose, PENDING, now_text()))
        return n == 1

    def set_status(self, username, status, decided_by) -> bool:
        _, n = self._run(
            "UPDATE site_users SET status = %s, decided_at = %s, decided_by = %s WHERE username = %s",
            (status, now_text(), decided_by, username))
        return n == 1

    def delete(self, username) -> bool:
        _, n = self._run("DELETE FROM site_users WHERE username = %s", (username,))
        return n == 1
