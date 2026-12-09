"""거시경제 지표(한국은행 ECOS) 테스트입니다."""
from app.data_store import DataStore
from app.ecos_client import EcosClient, EcosError, pick_indicators
from app.macro import MacroService
from app.user_store import SqliteBackend, UserStore

ROWS = [
    {"CLASS_NAME": "시장금리", "KEYSTAT_NAME": "국고채수익률(3년)", "DATA_VALUE": "2.71", "CYCLE": "20261205", "UNIT_NAME": "연%"},
    {"CLASS_NAME": "통화", "KEYSTAT_NAME": "M2(광의통화)", "DATA_VALUE": "4100", "CYCLE": "202610", "UNIT_NAME": "조원"},
    {"CLASS_NAME": "시장금리", "KEYSTAT_NAME": "한국은행 기준금리", "DATA_VALUE": "2.5", "CYCLE": "20261205", "UNIT_NAME": "연%"},
    {"CLASS_NAME": "환율", "KEYSTAT_NAME": "원/달러 환율(종가 15:30)", "DATA_VALUE": "1392.5", "CYCLE": "20261205", "UNIT_NAME": "원"},
    {"CLASS_NAME": "물가", "KEYSTAT_NAME": "소비자물가지수", "DATA_VALUE": "", "CYCLE": "202611", "UNIT_NAME": "2020=100"},
]


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


class FakeSession:
    def __init__(self, body):
        self.body, self.calls = body, []

    def get(self, url, timeout):
        self.calls.append(url)
        return FakeResponse(self.body)


def test_pick_indicators_keeps_wanted_order_and_skips_empty():
    picked = pick_indicators(ROWS)
    assert [p["name"] for p in picked] == ["한국은행 기준금리", "국고채수익률(3년)", "원/달러 환율(종가 15:30)"]
    assert picked[0] == {"name": "한국은행 기준금리", "value": "2.5", "unit": "연%", "time": "20261205", "group": "시장금리"}


def test_ecos_client_reads_rows_and_reports_errors():
    session = FakeSession({"KeyStatisticList": {"list_total_count": 5, "row": ROWS}})
    assert len(EcosClient("KEY", session=session).key_statistics()) == 5
    assert "/KeyStatisticList/KEY/json/kr/" in session.calls[0]
    bad = FakeSession({"RESULT": {"CODE": "INFO-100", "MESSAGE": "인증키가 유효하지 않습니다."}})
    try:
        EcosClient("x", session=bad).key_statistics()
        raise AssertionError("오류가 나야 함")
    except EcosError as exc:
        assert "인증키가 유효하지 않습니다" in str(exc)


def test_macro_service_caches_and_handles_missing_key(tmp_path):
    store = DataStore(UserStore(SqliteBackend(str(tmp_path / "m.sqlite3"))))
    assert MacroService(store).indicators()["status"] == "unavailable"
    session = FakeSession({"KeyStatisticList": {"row": ROWS}})
    service = MacroService(store, client=EcosClient("k", session=session))
    first, second = service.indicators(), service.indicators()
    assert first["status"] == "ok" and second["items"] == first["items"] and len(session.calls) == 1
    failing = MacroService(DataStore(UserStore(SqliteBackend(str(tmp_path / "n.sqlite3")))),
                           client=EcosClient("k", session=FakeSession({"RESULT": {"MESSAGE": "한도 초과"}})))
    result = failing.indicators()
    assert result["status"] == "unavailable" and "한도 초과" in result["reason"]


def test_demo_macro_is_labeled_example(demo_app):
    result = demo_app.extensions["macro"].indicators()
    assert result["demo"] and all("예시" in item["name"] for item in result["items"])
