"""기업리스크 보고서를 저장하는 곳입니다. 회원 정보와 같은 DB(배포: Neon Postgres, 내 컴퓨터: SQLite)를 씁니다.

보고서는 비용이 드는 결과라서 한 번 만들면 저장해 두고, 관리자·회원 모두 저장된 보고서를 다시 봅니다.
"""
import json
import time
import uuid

from .user_store import SqliteBackend, UserStore, UserStoreError, now_text

RUNNING, DONE, FAILED, DELETED = "running", "done", "failed", "deleted"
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
    error             TEXT,
    final_opinion     TEXT,
    opinion_updated_at TEXT,
    opinion_updated_by TEXT
)
"""

# 이미 만들어진 표(예전 버전)에 나중에 추가한 칸. 없으면 추가하고, 있으면 그냥 넘어갑니다.
ADDED_COLUMNS = ["final_opinion TEXT", "opinion_updated_at TEXT", "opinion_updated_by TEXT"]
MAX_OPINION = 5000  # 최종 의견 최대 글자 수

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
            self._add_missing_columns()
            self._ready = True
        return self.users._run(sql, params)

    def _add_missing_columns(self):
        sqlite = isinstance(self.users.backend, SqliteBackend)
        for column in ADDED_COLUMNS:
            sql = f"ALTER TABLE risk_reports ADD COLUMN {'' if sqlite else 'IF NOT EXISTS '}{column}"
            try:
                self.users._run(sql)
            except UserStoreError:
                pass  # SQLite: 이미 있는 칸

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
        rows, _ = self._run("SELECT * FROM risk_reports WHERE corp_code = %s AND status != %s "
                            "ORDER BY started_epoch DESC LIMIT %s", (corp_code, DELETED, limit))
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

    def list_reports(self, sort: str = "recent") -> list[dict]:
        """완성된 보고서 목록(가벼운 정보만). sort: recent(최근 등록순) / oldest(오래된 등록순) / name(기업명 가나다순)"""
        rows, _ = self._run(
            "SELECT id, corp_code, corp_name, mode, created_by, created_at, finished_at, started_epoch, cost_usd, "
            "verification_json, report_json, final_opinion, opinion_updated_at FROM risk_reports WHERE status = %s",
            (DONE,))
        records = [_decode(r) for r in rows]
        for r in records:
            r["started_epoch"] = float(r.get("started_epoch") or 0)
        records.sort(key=lambda r: r["started_epoch"], reverse=(sort != "oldest"))
        if sort == "name":
            records.sort(key=lambda r: r["corp_name"])  # 같은 기업은 최근 것이 먼저(안정 정렬)
        return records

    def update_opinion(self, report_id, text: str, updated_by: str) -> bool:
        _, n = self._run("UPDATE risk_reports SET final_opinion = %s, opinion_updated_at = %s, opinion_updated_by = %s "
                         "WHERE id = %s AND status = %s",
                         (text[:MAX_OPINION] if text.strip() else None, now_text(), updated_by, report_id, DONE))
        return n == 1

    def delete(self, report_id) -> bool:
        """보고서 내용을 지웁니다. 쓴 비용은 이번 달 예산 계산에 남아야 하므로 비용 기록 한 줄만 남깁니다."""
        _, n = self._run(
            "UPDATE risk_reports SET status = %s, evidence_json = %s, report_json = NULL, research_json = NULL, "
            "verification_json = NULL, final_opinion = NULL WHERE id = %s AND status != %s AND status != %s",
            (DELETED, "[]", report_id, RUNNING, DELETED))
        return n == 1

    def month_cost(self, month: str) -> float:
        """month 예: '2026-12'. 그달에 쓴 AI 비용(달러, 실패한 호출 포함)."""
        rows, _ = self._run("SELECT COALESCE(SUM(cost_usd), 0) AS total FROM risk_reports WHERE created_at LIKE %s",
                            (month + "%",))
        return float(rows[0]["total"] or 0)
