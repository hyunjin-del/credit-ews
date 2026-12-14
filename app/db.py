"""SQLite 데이터베이스를 다루는 파일입니다.

SQLite는 파일 하나로 된 데이터베이스라 따로 설치할 필요가 없습니다.
테이블은 두 개입니다.
- corps: DART 회사 고유번호 목록 (검색용)
- api_cache: DART API 응답을 저장해 두는 캐시 (같은 요청을 반복하지 않기 위해)
"""
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS corps (
    corp_code   TEXT PRIMARY KEY,   -- DART 고유번호 (8자리)
    corp_name   TEXT NOT NULL,      -- 회사명
    stock_code  TEXT,               -- 종목코드 (상장사만, 6자리)
    modify_date TEXT                -- DART에서 마지막으로 바뀐 날짜
);
CREATE INDEX IF NOT EXISTS idx_corps_name ON corps(corp_name);
CREATE INDEX IF NOT EXISTS idx_corps_stock ON corps(stock_code);

CREATE TABLE IF NOT EXISTS api_cache (
    cache_key  TEXT PRIMARY KEY,    -- 어떤 요청인지 나타내는 이름
    payload    TEXT NOT NULL,       -- 응답 내용(JSON 문자열)
    fetched_at REAL NOT NULL        -- 저장한 시각(초)
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class Database:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _connect(self):
        """DB에 연결하고, 작업이 끝나면 저장(commit)한 뒤 연결을 닫습니다."""
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ---------- 캐시 ----------
    def cache_get(self, key: str, max_age_seconds: float):
        """저장된 값이 max_age_seconds보다 새것이면 돌려주고, 아니면 None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload, fetched_at FROM api_cache WHERE cache_key = ?", (key,)
            ).fetchone()
        if row is None or time.time() - row["fetched_at"] > max_age_seconds:
            return None
        return json.loads(row["payload"])

    def cache_set(self, key: str, value) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO api_cache (cache_key, payload, fetched_at) VALUES (?, ?, ?)",
                (key, json.dumps(value, ensure_ascii=False), time.time()),
            )

    # ---------- 회사 고유번호 ----------
    def cache_delete_prefix(self, prefix: str) -> None:
        """이 글자로 시작하는 저장분을 지웁니다(새 보고서가 나와 다시 받아야 할 때)."""
        with self._connect() as conn:
            conn.execute("DELETE FROM api_cache WHERE substr(cache_key, 1, ?) = ?", (len(prefix), prefix))

    def replace_corps(self, corps: list[dict]) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM corps")
            conn.executemany(
                "INSERT INTO corps (corp_code, corp_name, stock_code, modify_date) "
                "VALUES (:corp_code, :corp_name, :stock_code, :modify_date)",
                corps,
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('corps_updated_at', ?)",
                (str(time.time()),),
            )

    def corps_updated_at(self) -> float | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'corps_updated_at'").fetchone()
        return float(row["value"]) if row else None

    def count_corps(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM corps").fetchone()[0]

    def search_corps(self, query: str, limit: int = 30) -> list[dict]:
        """회사명(일부), 종목코드(6자리), 고유번호(8자리)로 찾습니다. 상장사를 먼저 보여 줍니다."""
        q = query.strip()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT corp_code, corp_name, stock_code FROM corps
                WHERE corp_name LIKE ? OR stock_code = ? OR corp_code = ?
                ORDER BY
                    CASE WHEN corp_name = ? THEN 0 ELSE 1 END,
                    CASE WHEN stock_code IS NOT NULL AND stock_code != '' THEN 0 ELSE 1 END,
                    LENGTH(corp_name)
                LIMIT ?
                """,
                (f"%{q}%", q, q, q, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def listed_corps(self) -> list[dict]:
        """상장사(종목코드가 있는 회사) 목록. 동종업계 비교 대상을 찾을 때 씁니다."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT corp_code, corp_name, stock_code FROM corps "
                "WHERE stock_code IS NOT NULL AND TRIM(stock_code) != '' ORDER BY corp_code"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_corp(self, corp_code: str) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT corp_code, corp_name, stock_code FROM corps WHERE corp_code = ?",
                (corp_code,),
            ).fetchone()
        return dict(row) if row else None
