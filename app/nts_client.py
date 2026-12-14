"""국세청 사업자등록 상태조회 API를 호출하는 파일입니다(선택 기능).

공공데이터포털(data.go.kr)의 "국세청_사업자등록정보 진위확인 및 상태조회 서비스"를 씁니다.
.env에 NTS_API_KEY가 없으면 이 기능은 건너뛰고, 화면에 "확인 안 함"으로 표시합니다.
"""
import requests

STATUS_URL = "https://api.odcloud.kr/api/nts-businessman/v1/status"

# 납세자 상태 코드: 01 계속사업자, 02 휴업자, 03 폐업자
STATUS_LABELS = {"01": "계속사업자", "02": "휴업자", "03": "폐업자"}


class NtsError(Exception):
    pass


class NtsClient:
    def __init__(self, api_key: str, timeout: float = 15.0, session: requests.Session | None = None):
        if not api_key:
            raise ValueError("NTS_API_KEY가 비어 있습니다.")
        self.api_key = api_key
        self.timeout = timeout
        self.session = session or requests.Session()

    def business_status(self, bizr_no: str) -> dict:
        """사업자등록번호(숫자 10자리)의 현재 상태. 예: {"code": "01", "label": "계속사업자", "end_date": ""}"""
        number = "".join(ch for ch in bizr_no if ch.isdigit())
        if len(number) != 10:
            raise NtsError("사업자등록번호가 10자리가 아닙니다.")
        try:
            response = self.session.post(
                STATUS_URL, params={"serviceKey": self.api_key},
                json={"b_no": [number]}, timeout=self.timeout,
            )
            response.raise_for_status()
            item = (response.json().get("data") or [{}])[0]
        except (requests.RequestException, ValueError) as exc:
            raise NtsError(f"국세청 상태조회에 실패했습니다: {exc.__class__.__name__}") from exc  # 주소에 키가 있어 오류 글은 숨김
        code = item.get("b_stt_cd", "")
        return {
            "code": code,
            "label": STATUS_LABELS.get(code, item.get("tax_type", "") or "등록되지 않은 사업자"),
            "end_date": item.get("end_dt", ""),
        }
