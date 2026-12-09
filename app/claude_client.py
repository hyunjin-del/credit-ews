"""Claude API(Anthropic)를 부르는 파일입니다. 기업리스크 보고서에만 씁니다.

- 키: 환경변수 ANTHROPIC_API_KEY (platform.claude.com 에서 발급, 쓴 만큼 요금)
- 응답은 JSON 스키마로 받습니다(output_config.format). 형식이 깨지면 다시 요청합니다.
- 생각의 깊이는 output_config.effort 로 정합니다.
- 외부 이슈 조사에는 웹 검색 도구(web_search)를 씁니다. 검색 1회당 $0.01이 토큰 요금에 더해집니다.
"""
import json
import time

import requests

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
RETRY_STATUS = {429, 500, 502, 503, 504, 529}
WEB_SEARCH_TOOL = "web_search_20250305"  # 기본 웹 검색(코드 실행 없이 바로 검색)
MAX_CONTINUATIONS = 4  # 검색이 길어져 API가 잠시 멈추면(pause_turn) 이어서 요청하는 최대 횟수


class ClaudeError(Exception):
    """Claude API 호출 실패. usage에는 실패 전까지 쓴 토큰이 들어 있을 수 있습니다."""

    def __init__(self, message: str, usage: dict | None = None, status: int | None = None, detail: str = ""):
        super().__init__(message)
        self.usage = usage or {}
        self.status = status   # HTTP 상태 코드(있으면)
        self.detail = detail   # Claude 서버의 원래 오류 문구(영어)


def _korean_error(status: int, body: dict) -> str:
    message = (body.get("error") or {}).get("message", "") if isinstance(body, dict) else ""
    lowered = message.lower()
    if status == 401:
        return "Claude API 키가 올바르지 않습니다. ANTHROPIC_API_KEY 값을 확인해 주세요."
    if status == 403:
        return "이 API 키로는 요청할 권한이 없습니다."
    if "web search" in lowered and "not enabled" in lowered:
        return "이 API 계정에서 웹 검색이 꺼져 있습니다. Claude Console의 설정에서 웹 검색을 켜 주세요."
    if "credit balance" in lowered or "billing" in lowered:
        return "Claude API 크레딧 잔액이 부족합니다. platform.claude.com 에서 충전해 주세요."
    if status == 429:
        return "Claude API 사용 한도를 넘었습니다. 잠시 뒤 다시 시도해 주세요."
    if status in (529, 503):
        return "Claude 서버가 혼잡합니다. 잠시 뒤 다시 시도해 주세요."
    return f"Claude API 오류({status}): {message[:200] or '알 수 없는 오류'}"


class ClaudeClient:
    def __init__(self, api_key: str, session: requests.Session | None = None, timeout: int = 600,
                 max_retries: int = 3, sleep=time.sleep):
        self.api_key = api_key
        self.session = session or requests.Session()
        self.timeout = timeout
        self.max_retries = max_retries
        self.sleep = sleep

    def _post(self, body: dict) -> dict:
        headers = {"x-api-key": self.api_key, "anthropic-version": API_VERSION,
                   "content-type": "application/json"}
        for attempt in range(self.max_retries + 1):
            try:
                res = self.session.post(API_URL, headers=headers, data=json.dumps(body), timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt == self.max_retries:
                    raise ClaudeError(f"Claude 서버에 연결하지 못했습니다: {exc.__class__.__name__}") from exc
                self.sleep(2 ** attempt * 5)
                continue
            try:
                data = res.json()
            except ValueError:
                data = {}
            if res.status_code == 200:
                return data
            if res.status_code in RETRY_STATUS and attempt < self.max_retries:
                wait = res.headers.get("retry-after")
                self.sleep(min(float(wait), 60) if wait and wait.replace(".", "", 1).isdigit() else 2 ** attempt * 5)
                continue
            detail = (data.get("error") or {}).get("message", "") if isinstance(data, dict) else ""
            raise ClaudeError(_korean_error(res.status_code, data), status=res.status_code, detail=detail)
        raise ClaudeError("Claude API 요청에 실패했습니다.")  # pragma: no cover

    def create_json(self, *, model: str, system: str, user: str, schema: dict, max_tokens: int,
                    effort: str = "high", format_retries: int = 1) -> tuple[dict, dict]:
        """JSON 스키마에 맞는 답을 받아 (답, 토큰 사용량)을 돌려줍니다. 사용량은 재시도분까지 합칩니다."""
        body = {
            "model": model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        }
        total = {"input_tokens": 0, "output_tokens": 0}
        for attempt in range(format_retries + 1):
            data = self._post(body)
            usage = data.get("usage") or {}
            for key in total:
                total[key] += int(usage.get(key) or 0)
            stop = data.get("stop_reason")
            if stop == "refusal":
                raise ClaudeError("Claude가 이 요청에 대한 답을 거절했습니다.", total)
            if stop == "max_tokens":
                raise ClaudeError("Claude의 답이 너무 길어 중간에 잘렸습니다.", total)
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
            try:
                return json.loads(text), total
            except ValueError:
                if attempt == format_retries:
                    raise ClaudeError("Claude의 답이 정해진 형식(JSON)이 아니었습니다.", total)
        raise ClaudeError("Claude 응답을 읽지 못했습니다.", total)  # pragma: no cover

    def create_with_search(self, *, model: str, system: str, user: str, max_uses: int, max_tokens: int,
                           effort: str = "medium", allowed_domains: list[str] | None = None) -> tuple[list[dict], dict]:
        """웹 검색을 허용하고 답을 받습니다. (응답 블록 전체, 사용량{input/output tokens, web_search_requests})
        allowed_domains를 주면 그 도메인(하위 도메인 포함)에서만 검색합니다. 그중 검색할 수 없는 도메인이 있어
        요청이 거절되면, 오류에 나온 도메인만 빼고 한 번 다시 요청합니다."""
        tool = {"type": WEB_SEARCH_TOOL, "name": "web_search", "max_uses": max_uses,
                "user_location": {"type": "approximate", "country": "KR", "timezone": "Asia/Seoul"}}
        if allowed_domains:
            tool["allowed_domains"] = list(allowed_domains)
        body = {"model": model, "max_tokens": max_tokens, "system": system, "tools": [tool],
                "messages": [{"role": "user", "content": user}], "output_config": {"effort": effort}}
        total = {"input_tokens": 0, "output_tokens": 0, "web_search_requests": 0}
        content: list[dict] = []
        retried_domains = False
        attempts = 0
        while attempts <= MAX_CONTINUATIONS:
            attempts += 1
            try:
                data = self._post(body)
            except ClaudeError as exc:
                rejected = [d for d in tool.get("allowed_domains", []) if d in (exc.detail or "")]
                if exc.status == 400 and rejected and not retried_domains and not content:
                    tool["allowed_domains"] = [d for d in tool["allowed_domains"] if d not in rejected]
                    retried_domains = True
                    attempts -= 1
                    if tool["allowed_domains"]:
                        continue
                exc.usage = dict(total)
                raise
            usage = data.get("usage") or {}
            total["input_tokens"] += int(usage.get("input_tokens") or 0)
            total["output_tokens"] += int(usage.get("output_tokens") or 0)
            total["web_search_requests"] += int((usage.get("server_tool_use") or {}).get("web_search_requests") or 0)
            content += data.get("content", [])
            stop = data.get("stop_reason")
            if stop == "refusal":
                raise ClaudeError("Claude가 이슈 조사 요청에 대한 답을 거절했습니다.", total)
            if stop != "pause_turn":
                break
            # 검색이 길어져 잠시 멈춤 → 지금까지의 답을 그대로 돌려보내 이어서 진행
            body["messages"] = [{"role": "user", "content": user}, {"role": "assistant", "content": content}]
        return content, total
