"""DART 응답 처리(정상, 오류, 데이터 없음, ZIP 해석)를 확인하는 테스트입니다. 실제 인터넷은 쓰지 않습니다."""
import io
import zipfile

import pytest

from app.dart_client import DartClient, DartError, NoDataError, parse_corp_code_zip


class FakeResponse:
    def __init__(self, payload=None, content=b""):
        self._payload = payload
        self.content = content

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.last = None

    def get(self, url, params=None, timeout=None):
        self.last = (url, params)
        return self.response


def test_api_key_is_sent_and_list_returned():
    session = FakeSession(FakeResponse({"status": "000", "list": [{"account_nm": "매출액"}]}))
    client = DartClient("my-key", session=session)
    rows = client.get_financial_statements("00126380", 2025)
    assert rows == [{"account_nm": "매출액"}]
    url, params = session.last
    assert url.endswith("fnlttSinglAcntAll.json")
    assert params["crtfc_key"] == "my-key"
    assert params["reprt_code"] == "11011" and params["fs_div"] == "CFS"


def test_status_013_raises_no_data():
    client = DartClient("k", session=FakeSession(FakeResponse({"status": "013", "message": "조회된 데이타가 없습니다."})))
    with pytest.raises(NoDataError):
        client.get_company("00000000")


def test_wrong_key_gives_korean_message():
    client = DartClient("k", session=FakeSession(FakeResponse({"status": "010", "message": "등록되지 않은 키입니다."})))
    with pytest.raises(DartError) as info:
        client.get_company("00126380")
    assert "인증키" in str(info.value)


def test_empty_key_is_rejected():
    with pytest.raises(ValueError):
        DartClient("")


def test_parse_corp_code_zip():
    xml = (
        "<result><list><corp_code>00126380</corp_code><corp_name>테스트전자</corp_name>"
        "<stock_code>005930</stock_code><modify_date>20260101</modify_date></list>"
        "<list><corp_code>00000002</corp_code><corp_name>비상장회사</corp_name>"
        "<stock_code> </stock_code><modify_date>20260101</modify_date></list></result>"
    ).encode("utf-8")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("CORPCODE.xml", xml)
    corps = parse_corp_code_zip(buf.getvalue())
    assert corps[0] == {"corp_code": "00126380", "corp_name": "테스트전자", "stock_code": "005930", "modify_date": "20260101"}
    assert corps[1]["stock_code"] is None  # 비상장사는 종목코드가 비어 있음


def test_corp_code_error_response_is_reported():
    error_xml = b"<result><status>010</status><message>key error</message></result>"
    client = DartClient("k", session=FakeSession(FakeResponse(content=error_xml)))
    with pytest.raises(DartError) as info:
        client.download_corp_codes()
    assert info.value.status == "010"
