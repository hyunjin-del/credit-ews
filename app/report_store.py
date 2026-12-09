"""기업리스크 보고서를 저장하는 곳입니다. 회원 정보와 같은 DB(배포: Neon Postgres, 내 컴퓨터: SQLite)를 씁니다.

보고서는 비용이 드는 결과라서 한 번 만들면 저장해 두고, 관리자·회원 모두 저장된 보고서를 다시 봅니다.
"""
import json
import time
import uuid

from .user_store import UserStore, now_text

RUNNING, DONE, FAILED = "running", "done", "failed"
STALE_SECONDS = 20 * 60  # 이 시간이 지나도 '작성 중'이면 서버가 재시작된 것으로 보고 실패 처리

SCHEMA = """
CREATE TABLE IF NOT EXISTS risk_reports (
    id                TEXT PRIMARY KEY,
    corp_code         TEXT NOT NULL,
    corp_name         TEXT NOT NULL,
    mode              TEXT NOT NULL,
    status            TEXT NOT NULL,
    created_by        TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    started_epoch     DOUBLE PRECISION NOT NULL,
    finished_at       TEXT,
    data_as_of        TEXT NOT NULL,
    evidence_json     TEXT NOT NULL,
    report_json       TEXT,
    research_json     TEXT,
    verification_json TEXT,
    stages_json       TEXT,
    cost_usd          DOUBLE PRECISION NOT NULL DEFAULT 0,
    error             TEXT
)
"""

_JSON_FIELDS = {"evidence_json": "evidence", "report_json": "report", "verification_json": "verification",
                "stages_json": "stages", "research_json": "research"}


def _decode(row: dict | None) -> dict | None:
    if row is None:
        return None
    record = dict(row)
    for column, key in _JSON_FIELDS.items():
        value = record.pop(column, None)
        record[key] = json.loads(value) if value else None
    record["cost_usd"] = float(record.get("cost_usd") or 0)
    return record


class ReportStore:
    def __init__(self, user_store: UserStore, clock=time.time):
        self.users = user_store  # 같은 DB 연결과 오류 처리를 함께 씁니다
        self.clock = clock
        self._ready = False

    @property
    def persistent(self) -> bool:
        return self.users.persistent

    def _run(self, sql, params=()):
        if not self._ready:
            self.users._run(SCHEMA)
            self._ready = True
        return self.users._run(sql, params)

    # ---------- 쓰기 ----------
    def start(self, corp_code, corp_name, mode, created_by, data_as_of, evidence) -> str:
        report_id = uuid.uuid4().hex
        self._run(
            "INSERT INTO risk_reports (id, corp_code, corp_name, mode, status, created_by, created_at, started_epoch, "
            "data_as_of, evidence_json) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (report_id, corp_code, corp_name, mode, RUNNING, created_by, now_text(), self.clock(), data_as_of,
             json.dumps(evidence, ensure_ascii=False)))
        return report_id

    def finish(self, report_id, report, evidence, verification, research, stages, cost):
        dump = lambda value: json.dumps(value, ensure_ascii=False)  # noqa: E731
        self._run(
            "UPDATE risk_reports SET status = %s, finished_at = %s, report_json = %s, evidence_json = %s, "
            "verification_json = %s, research_json = %s, stages_json = %s, cost_usd = %s WHERE id = %s",
            (DONE, now_text(), dump(report), dump(evidence), dump(verification), dump(research), dump(stages), cost,
             report_id))

    def fail(self, report_id, error, stages=None, cost=0.0):
        self._run(
            "UPDATE risk_reports SET status = %s, finished_at = %s, error = %s, stages_json = %s, cost_usd = %s "
            "WHERE id = %s",
            (FAILED, now_text(), error[:500], json.dumps(stages or [], ensure_ascii=False), cost, report_id))

    def _expire_stale(self, corp_code):
        cutoff = self.clock() - STALE_SECONDS
        self._run("UPDATE risk_reports SET status = %s, finished_at = %s, error = %s "
                  "WHERE corp_code = %s AND status = %s AND started_epoch < %s",
                  (FAILED, now_text(), "서버가 다시 시작되어 작성이 중단되었습니다. 다시 만들어 주세요.",
                   corp_code, RUNNING, cutoff))

    # ---------- 읽기 ----------
    def get(self, report_id) -> dict | None:
        rows, _ = self._run("SELECT * FROM risk_reports WHERE id = %s", (report_id,))
        return _decode(rows[0]) if rows else None

    def history(self, corp_code, limit=10) -> list[dict]:
        self._expire_stale(corp_code)
        rows, _ = self._run("SELECT * FROM risk_reports WHERE corp_code = %s ORDER BY started_epoch DESC LIMIT %s",
                            (corp_code, limit))
        return [_decode(r) for r in rows]

    def latest_done(self, corp_code) -> dict | None:
        rows, _ = self._run("SELECT * FROM risk_reports WHERE corp_code = %s AND status = %s "
                            "ORDER BY started_epoch DESC LIMIT 1", (corp_code, DONE))
        return _decode(rows[0]) if rows else None

    def running(self, corp_code) -> dict | None:
        self._expire_stale(corp_code)
        rows, _ = self._run("SELECT * FROM risk_reports WHERE corp_code = %s AND status = %s "
                            "ORDER BY started_epoch DESC LIMIT 1", (corp_code, RUNNING))
        return _decode(rows[0]) if rows else None

    def month_cost(self, month: str) -> float:
        """month 예: '2026-12'. 그달에 쓴 AI 비용(달러, 실패한 호출 포함)."""
        rows, _ = self._run("SELECT COALESCE(SUM(cost_usd), 0) AS total FROM risk_reports WHERE created_at LIKE %s",
                            (month + "%",))
        return float(rows[0]["total"] or 0)
