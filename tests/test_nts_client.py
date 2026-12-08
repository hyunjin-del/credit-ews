"""국세청 사업자 상태조회 응답 처리를 확인하는 테스트입니다. 실제 인터넷은 쓰지 않습니다."""
import pytest

from app.nts_client import NtsClient, NtsError


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.sent = None

    def post(self, url, params=None, json=None, timeout=None):
        self.sent = (url, params, json)
        return FakeResponse(self.payload)


def test_closed_business_is_parsed():
    session = FakeSession({"data": [{"b_no": "1234567890", "b_stt_cd": "03", "end_dt": "20261130"}]})
    status = NtsClient("key", session=session).business_status("123-45-67890")
    assert status == {"code": "03", "label": "폐업자", "end_date": "20261130"}
    _url, params, body = session.sent
    assert params["serviceKey"] == "key" and body == {"b_no": ["1234567890"]}  # 하이픈 제거


def test_invalid_number_is_rejected():
    with pytest.raises(NtsError):
        NtsClient("key", session=FakeSession({})).business_status("123")
