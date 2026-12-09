"""거시경제 지표(한국은행 ECOS). AI 없이 숫자만 가져오며, 12시간 동안 저장해 두고 씁니다."""
import logging
from datetime import datetime

from . import demo_data
from .ecos_client import EcosClient, EcosError, pick_indicators
from .user_store import UserStoreError

log = logging.getLogger(__name__)
MACRO_TTL = 12 * 3600
CACHE_KEY = "macro:ecos_key_statistics"


class MacroService:
    def __init__(self, data_store, api_key: str = "", demo: bool = False, client: EcosClient | None = None):
        self.store = data_store
        self.demo = demo
        self.client = client or (EcosClient(api_key) if api_key else None)

    def indicators(self) -> dict:
        if self.demo:
            return {"status": "ok", "items": demo_data.MACRO, "fetched_at": "예시 값", "demo": True}
        if self.client is None:
            return {"status": "unavailable", "items": [],
                    "reason": "한국은행 ECOS 키(ECOS_API_KEY)가 없어 거시경제 지표를 가져오지 않았습니다."}
        try:
            cached = self.store.get(CACHE_KEY, MACRO_TTL)
        except UserStoreError:
            cached = None
        if cached:
            return {"status": "ok", **cached}
        try:
            items = pick_indicators(self.client.key_statistics())
        except EcosError as exc:
            return {"status": "unavailable", "items": [], "reason": str(exc)}
        if not items:
            return {"status": "unavailable", "items": [], "reason": "한국은행 100대 지표에서 필요한 지표를 찾지 못했습니다."}
        value = {"items": items, "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M")}
        try:
            self.store.put(CACHE_KEY, value)
        except UserStoreError:
            log.exception("거시지표 저장 실패")
        return {"status": "ok", **value}
