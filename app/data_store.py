"""오래 보관할 자료를 회원 DB(배포: Neon Postgres, 내 컴퓨터: SQLite)에 저장합니다.

Render 무료 서버는 다시 시작할 때 파일이 지워지므로, 모으는 데 시간이 걸리는 자료는 여기에 둡니다.
- corp_industry: 상장사별 업종코드(동종업계 비교 대상 찾기)
- kv_cache: 업종 통계·거시경제 지표·작업 진행 상황 같은 계산 결과
"""
import json
import time

from .user_store import UserStore, now_text

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS corp_industry (
        corp_code   TEXT PRIMARY KEY,
        corp_name   TEXT NOT NULL,
        stock_code  TEXT,
        induty_code TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS kv_cache (
        cache_key     TEXT PRIMARY KEY,
        value_json    TEXT NOT NULL,
        updated_epoch DOUBLE PRECISION NOT NULL
    )""",
]


class DataStore:
    def __init__(self, user_store: UserStore, clock=time.time):
        self.users = user_store
        self.clock = clock
        self._ready = False

    @property
    def persistent(self) -> bool:
        return self.users.persistent

    def _run(self, sql, params=()):
        if not self._ready:
            for statement in SCHEMA:
                self.users._run(statement)
            self._ready = True
        return self.users._run(sql, params)

    # ---------- 계산 결과 보관 ----------
    def get(self, key: str, max_age: float | None = None):
        rows, _ = self._run("SELECT value_json, updated_epoch FROM kv_cache WHERE cache_key = %s", (key,))
        if not rows:
            return None
        if max_age is not None and self.clock() - float(rows[0]["updated_epoch"]) > max_age:
            return None
        return json.loads(rows[0]["value_json"])

    def put(self, key: str, value) -> None:
        text = json.dumps(value, ensure_ascii=False)
        _, n = self._run("UPDATE kv_cache SET value_json = %s, updated_epoch = %s WHERE cache_key = %s",
                         (text, self.clock(), key))
        if n == 0:
            self._run("INSERT INTO kv_cache (cache_key, value_json, updated_epoch) VALUES (%s, %s, %s) "
                      "ON CONFLICT (cache_key) DO NOTHING", (key, text, self.clock()))

    # ---------- 업종 지도 ----------
    def save_industry(self, corp_code, corp_name, stock_code, induty_code) -> None:
        _, n = self._run("UPDATE corp_industry SET corp_name = %s, stock_code = %s, induty_code = %s, updated_at = %s "
                         "WHERE corp_code = %s", (corp_name, stock_code, induty_code, now_text(), corp_code))
        if n == 0:
            self._run("INSERT INTO corp_industry (corp_code, corp_name, stock_code, induty_code, updated_at) "
                      "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (corp_code) DO NOTHING",
                      (corp_code, corp_name, stock_code, induty_code, now_text()))

    def mapped_codes(self) -> set[str]:
        rows, _ = self._run("SELECT corp_code FROM corp_industry")
        return {r["corp_code"] for r in rows}

    def industry_count(self) -> int:
        rows, _ = self._run("SELECT COUNT(*) AS n FROM corp_industry")
        return int(rows[0]["n"])

    def peers(self, prefix: str, exclude: str) -> list[dict]:
        """업종코드가 prefix로 시작하는 상장사(자기 자신 제외)."""
        rows, _ = self._run("SELECT corp_code, corp_name, stock_code, induty_code FROM corp_industry "
                            "WHERE induty_code LIKE %s AND corp_code != %s AND stock_code IS NOT NULL "
                            "ORDER BY corp_code", (prefix + "%", exclude))
        return rows
