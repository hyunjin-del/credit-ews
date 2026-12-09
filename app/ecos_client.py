"""한국은행 경제통계시스템(ECOS) Open API에서 주요 거시경제 지표를 가져옵니다.

- 키: 환경변수 ECOS_API_KEY (ecos.bok.or.kr 에서 무료 발급). 없으면 거시경제 지표를 건너뜁니다.
- '100대 통계지표'(KeyStatisticList) 한 번 호출로 기준금리·환율·물가·금리 등의 최신값을 받습니다.
"""
import requests

KEY_STAT_URL = "https://ecos.bok.or.kr/api/KeyStatisticList/{key}/json/kr/1/200"

# 여신 심사에서 주로 보는 지표 (이름에 이 글자가 들어간 지표를 이 순서대로 고름)
WANTED = ["기준금리", "콜금리", "국고채", "회사채", "CD", "원/달러", "원/미국달러", "원/엔", "원/위안",
          "소비자물가", "생산자물가", "경제성장률", "실업률", "경상수지", "수출", "가계신용"]
MAX_INDICATORS = 12


class EcosError(Exception):
    pass


class EcosClient:
    def __init__(self, api_key: str, session: requests.Session | None = None, timeout: float = 20.0):
        self.api_key = api_key
        self.session = session or requests.Session()
        self.timeout = timeout

    def key_statistics(self) -> list[dict]:
        try:
            res = self.session.get(KEY_STAT_URL.format(key=self.api_key), timeout=self.timeout)
            res.raise_for_status()
            data = res.json()
        except (requests.RequestException, ValueError) as exc:
            raise EcosError(f"한국은행 ECOS에 연결하지 못했습니다: {exc.__class__.__name__}") from exc
        if "KeyStatisticList" not in data:
            message = (data.get("RESULT") or {}).get("MESSAGE", "알 수 없는 응답")
            raise EcosError(f"한국은행 ECOS 오류: {message}")
        return data["KeyStatisticList"].get("row", [])


def pick_indicators(rows: list[dict]) -> list[dict]:
    """100대 지표에서 여신 심사에 쓸 지표만 골라 {name, value, unit, time, group} 으로 정리합니다."""
    picked, seen = [], set()
    for keyword in WANTED:
        for row in rows:
            name = (row.get("KEYSTAT_NAME") or "").strip()
            value = (row.get("DATA_VALUE") or "").strip()
            if keyword in name and name not in seen and value:
                seen.add(name)
                picked.append({"name": name, "value": value, "unit": (row.get("UNIT_NAME") or "").strip(),
                               "time": (row.get("CYCLE") or "").strip(), "group": (row.get("CLASS_NAME") or "").strip()})
        if len(picked) >= MAX_INDICATORS:
            break
    return picked[:MAX_INDICATORS]
