"""기업리스크 보고서(F4 확장)·분석 모드(F6)·검증률(F11) 테스트입니다. 실제 Claude는 부르지 않습니다."""
import json
from decimal import Decimal

import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from app import risk_report as rr
from app.claude_client import ClaudeClient, ClaudeError
from app.report_store import ReportStore
from app.user_store import SqliteBackend, UserStore

CORP = "00126380"  # 가짜 DART의 '테스트전자'
FAILED_LI = 'class="sentence sentence-fail"'


# ---------------------------------------------------------------- 가짜 Claude
SEARCH_CONTENT = [
    {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "테스트전자 뉴스"}},
    {"type": "web_search_tool_result", "tool_use_id": "s1", "content": [
        {"type": "web_search_result", "url": "https://news.example/a", "title": "테스트전자 수주", "page_age": "2026-11-02",
         "encrypted_content": "x"},
        {"type": "web_search_result", "url": "https://news.example/b", "title": "부품 업황", "page_age": "2026-10-10",
         "encrypted_content": "y"},
        {"type": "web_search_result", "url": "https://news.example/unused", "title": "안 쓴 기사", "encrypted_content": "z"}]},
    {"type": "text", "text": "[기업] 2026년 11월 "},
    {"type": "text", "text": "테스트전자는 1,200억 원 규모 수주를 따냈다.", "citations": [
        {"type": "web_search_result_location", "url": "https://news.example/a", "title": "테스트전자 수주",
         "cited_text": "테스트전자가  1,200억 원 규모의 장비 공급 계약을 맺었다.", "encrypted_index": "i"}]},
    {"type": "text", "text": "\n\n[업종] "},
    {"type": "text", "text": "부품 수요가 줄었다.", "citations": [
        {"type": "web_search_result_location", "url": "https://news.example/b", "title": "부품 업황",
         "cited_text": "올해 부품 수요는 전년보다 8% 줄었다.", "encrypted_index": "j"},
        {"type": "web_search_result_location", "url": "https://news.example/b", "title": "부품 업황",
         "cited_text": "올해 부품 수요는 전년보다 8% 줄었다.", "encrypted_index": "j"}]},
]


class FakeClaude:
    def __init__(self, report=None, verify=None, error=None, search_error=None, usage=None):
        self.report, self.verify, self.error, self.search_error = report, verify, error, search_error
        self.usage = usage or {"input_tokens": 10_000, "output_tokens": 5_000}
        self.calls = []

    def create_with_search(self, **kwargs):
        self.calls.append({"kind": "search", **kwargs})
        if self.search_error:
            raise self.search_error
        return SEARCH_CONTENT, {"input_tokens": 20_000, "output_tokens": 2_000, "web_search_requests": 3}

    def create_json(self, **kwargs):
        self.calls.append({"kind": "json", **kwargs})
        if self.error:
            raise self.error
        if kwargs["schema"] is rr.REPORT_SCHEMA:
            return self.report, dict(self.usage)
        return self.verify, dict(self.usage)


def make_app(tmp_path, fake_client, **config):
    base = {"DEMO_MODE": False, "DART_API_KEY": "k", "DATABASE_PATH": str(tmp_path / "live.sqlite3"),
            "DART_CLIENT": fake_client, "SITE_USERS": "boss:pw-12345", "ON_RENDER": False, "SECRET_KEY": "t",
            "DATABASE_URL": "", "USERS_DB_PATH": str(tmp_path / "users.sqlite3"), "AI_SYNC": True,
            "AI_MONTHLY_BUDGET_USD": 10.0}
    base.update(config)
    app = create_app(base)
    app.config["TESTING"] = True
    return app


def blocks_for(app):
    overview = app.extensions["service"].company_overview(CORP)
    return {b.id: b for b in rr.build_blocks(overview)}


def good_report(app):
    """가짜 회사 자료와 맞는 보고서. 틀린 숫자 1문장, 없는 근거 ID 1문장을 일부러 넣음."""
    blocks = blocks_for(app)
    debt_id = sorted(i for i in blocks if i.endswith("-부채비율") and i.startswith("F-"))[-1]
    debt = blocks[debt_id].lines[0].replace("값: ", "")
    year = debt_id.split("-")[1]
    return {
        "summary": [{"text": "1,200억 원 규모 수주 보도가 있음. [E-1]", "evidence": ["E-1"]}],
        "overview": [{"text": "테스트전자는 유가증권시장 상장사임.", "evidence": ["C-개요"]}],
        "financial": [{"text": f"{year}년 부채비율은 {debt}임.", "evidence": [debt_id]},
                      {"text": f"{year}년 부채비율은 999.9%임.", "evidence": [debt_id]}],
        "disclosure": [{"text": "울린 경보 없음.", "evidence": ["W-R99"]}],
        "industry": [{"text": "동종업계 비교를 하지 못함.", "evidence": ["P-업종"]}],
        "external": [{"text": "부품 수요가 전년보다 8% 줄었다는 보도가 있음.", "evidence": ["E-2"]}],
        "to_check": [{"text": "수주 계약 조건 확인 필요.", "evidence": ["E-1"]}],
        "ratings": [{"area": "재무", "level": "낮음", "reason": f"{year}년 부채비율 {debt}임.", "evidence": [debt_id]},
                    {"area": "외부환경", "level": "보통", "reason": "부품 수요가 8% 줄었다는 보도가 있음.", "evidence": ["E-2"]},
                    {"area": "재무", "level": "높음", "reason": "중복은 무시", "evidence": []},
                    {"area": "업종", "level": "이상한값", "reason": "비교 불가", "evidence": []}],
    }


def all_pass(n):
    return {"results": [{"index": i, "verdict": "pass", "reason": "근거와 일치"} for i in range(n)]}


def post(client, path, data=None):
    with client.session_transaction() as s:
        s["csrf"] = "t"
    return client.post(path, data={**(data or {}), "csrf_token": "t"})


def signed_in(app, user="boss", password="pw-12345"):
    client = app.test_client()
    post(client, "/login", {"username": user, "password": password})
    return client


def fake_with_report(app):
    fake = app.extensions["claude"]
    fake.report = good_report(app)
    n = len(rr.flat_sentences(rr.normalize_report(fake.report)))
    fake.verify = all_pass(n)
    return fake, n


# ---------------------------------------------------------------- 웹 검색 결과 읽기
def test_parse_research_builds_issues_from_cited_text_only():
    issues, queries, text = rr.parse_research(SEARCH_CONTENT)
    assert queries == ["테스트전자 뉴스"]
    assert [i["url"] for i in issues] == ["https://news.example/a", "https://news.example/b"]  # 인용 안 된 기사는 제외
    assert issues[0]["scope"] == "기업" and issues[1]["scope"] == "업종"
    assert issues[0]["date"] == "2026-11-02" and issues[0]["quotes"] == ["테스트전자가 1,200억 원 규모의 장비 공급 계약을 맺었다."]
    assert issues[1]["quotes"] == ["올해 부품 수요는 전년보다 8% 줄었다."]  # 같은 인용은 한 번만
    assert "[업종]" in text
    blocks = rr.issue_blocks(issues)
    assert blocks[0].id == "E-1" and blocks[0].url == "https://news.example/a"
    assert Decimal("1200") in rr.numbers_in(blocks[0].text)  # 인용문의 숫자가 검증에 쓰임
    assert rr.issue_blocks([])[0].id == "E-없음"


# ---------------------------------------------------------------- 보고서 형식
def test_normalize_report_keeps_four_areas_once():
    report = rr.normalize_report({"summary": [{"text": "요약 [G-위험등급]", "evidence": ["G-위험등급"]}],
                                  "ratings": [{"area": "재무", "level": "높음", "reason": "a", "evidence": ["X"]},
                                              {"area": "재무", "level": "낮음", "reason": "b", "evidence": []},
                                              {"area": "업종", "level": "??", "reason": "c", "evidence": []}]})
    assert report["summary"][0]["text"] == "요약"
    assert [r["area"] for r in report["ratings"]] == rr.AREAS
    assert report["ratings"][0]["level"] == "높음" and report["ratings"][2]["level"] == "판단 불가"
    assert report["ratings"][3]["reason"] == "평가하지 않음"


def test_flat_sentences_puts_ratings_before_to_check():
    report = rr.normalize_report({"summary": [{"text": "a", "evidence": []}], "to_check": [{"text": "b", "evidence": []}]})
    sections = [s["section"] for s in rr.flat_sentences(report)]
    assert sections == ["summary", "ratings", "ratings", "ratings", "ratings", "to_check"]


def test_rating_sentences_are_checked_without_level_prefix():
    blocks = {"F-2025-부채비율": {"id": "F-2025-부채비율", "title": "2025년 부채비율", "lines": ["값: 52.9%"]}}
    ok = rr.code_check({"text": "재무 리스크 낮음: 2025년 부채비율 52.9%임.", "evidence": ["F-2025-부채비율"],
                        "level": "낮음"}, blocks)
    assert ok["ok"] and ok["numbers_total"] == 2
    assert rr.code_check({"text": "업종 리스크 판단 불가: 자료 없음", "evidence": [], "level": "판단 불가"}, blocks)["ok"]
    assert not rr.code_check({"text": "재무 리스크 높음: 이유", "evidence": [], "level": "높음"}, blocks)["ok"]


def test_numbers_and_code_check():
    assert [format(n, "f") for n in rr.numbers_in("영업이익 -1,234.5억 원, 2025-11-14 공시")] == ["-1234.5", "2025", "11", "14"]
    blocks = {"F-2025-부채비율": {"id": "F-2025-부채비율", "title": "2025년 부채비율", "lines": ["값: 686.7%"]}}
    assert rr.code_check({"text": "2025년 부채비율은 686.70%임.", "evidence": ["F-2025-부채비율"]}, blocks)["ok"]
    bad = rr.code_check({"text": "부채비율은 약 690%임.", "evidence": ["F-2025-부채비율", "X-1"]}, blocks)
    assert "없는 근거 ID: X-1" in bad["reasons"] and "690" in bad["reasons"][1]


# ---------------------------------------------------------------- 비용
def test_costs_include_searches_and_modes_are_ordered(live_app):
    assert rr.cost_usd("claude-opus-5-5", {"input_tokens": 1_000_000, "output_tokens": 0, "web_search_requests": 10}) == 4.1
    est = rr.estimate(list(blocks_for(live_app).values()), "테스트전자", "2026-12-08")
    assert 0 < est["basic"] < est["precise"] < est["best"] < 4
    assert rr.krw(1.0) == "약 1,350원"


# ---------------------------------------------------------------- 실행
def test_run_report_research_write_verify(live_app):
    fake = FakeClaude()
    fake.report = good_report(live_app)
    n = len(rr.flat_sentences(rr.normalize_report(fake.report)))
    fake.verify = all_pass(n)
    context = {"corp_name": "테스트전자", "stock_code": "005930", "industry_name": "전자부품 제조업", "as_of": "2026-12-08",
               "base_blocks": [b.to_dict() for b in blocks_for(live_app).values()]}
    result = rr.run_report(fake, "precise", context)
    search, write, verify = fake.calls
    assert search["kind"] == "search" and search["max_uses"] == 6 and search["model"] == "claude-opus-5-5"
    assert "테스트전자 (종목코드 005930)" in search["user"] and "전자부품 제조업" in search["user"]
    assert "[E-1] 테스트전자 수주" in write["user"] and "1,200억 원" in write["user"]
    assert "분야별 리스크 수준" in verify["user"]
    assert [s["stage"] for s in result["stages"]] == ["외부 이슈 검색", "보고서 작성", "독립 검증"]
    assert result["stages"][0]["searches"] == 3
    assert result["cost_usd"] == pytest.approx((20_000 * 4 + 2_000 * 20) / 1e6 + 0.03 + 2 * (10_000 * 4 + 5_000 * 20) / 1e6)
    v = result["verification"]
    assert v["sentence_total"] == n and v["sentence_passed"] == n - 2  # 틀린 숫자·없는 ID
    assert any(b["id"] == "E-2" for b in result["evidence"]) and result["research"]["issue_count"] == 2


def test_basic_mode_uses_sonnet_search_and_skips_ai_verification(live_app):
    fake = FakeClaude(report=good_report(live_app))
    context = {"corp_name": "x", "industry_name": "y", "as_of": "2026-12-08",
               "base_blocks": [b.to_dict() for b in blocks_for(live_app).values()]}
    result = rr.run_report(fake, "basic", context)
    assert [c["kind"] for c in fake.calls] == ["search", "json"]
    assert fake.calls[0]["model"] == "claude-sonnet-5-5" and fake.calls[0]["max_uses"] == 4
    assert not result["verification"]["ai_used"]


def test_failure_keeps_spent_usage():
    fake = FakeClaude(search_error=ClaudeError("웹 검색이 꺼져 있습니다", {"input_tokens": 1000, "output_tokens": 0,
                                                                     "web_search_requests": 1}))
    with pytest.raises(rr.ReportRunError) as exc:
        rr.run_report(fake, "precise", {"corp_name": "x", "industry_name": "y", "as_of": "d", "base_blocks": []})
    assert exc.value.stages[0]["stage"] == "실패한 호출" and exc.value.stages[0]["cost_usd"] == 0.014


# ---------------------------------------------------------------- Claude API 호출
class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses, self.requests = list(responses), []

    def post(self, url, headers, data, timeout):
        self.requests.append({"url": url, "headers": headers, "body": json.loads(data)})
        return self.responses.pop(0)


def ok_body(obj, stop="end_turn", usage=(100, 50)):
    return {"content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": json.dumps(obj)}],
            "stop_reason": stop, "usage": {"input_tokens": usage[0], "output_tokens": usage[1]}}


def test_client_sends_schema_effort_and_headers():
    session = FakeSession([FakeResponse(200, ok_body({"a": 1}))])
    result, usage = ClaudeClient("sk-test", session=session).create_json(
        model="claude-opus-5-5", system="sys", user="hi", schema={"type": "object"}, max_tokens=100, effort="high")
    req = session.requests[0]
    assert result == {"a": 1} and usage == {"input_tokens": 100, "output_tokens": 50}
    assert req["headers"]["x-api-key"] == "sk-test" and req["headers"]["anthropic-version"] == "2023-06-01"
    assert req["body"]["output_config"] == {"effort": "high", "format": {"type": "json_schema", "schema": {"type": "object"}}}


def test_client_web_search_continues_after_pause_turn():
    first = {"content": SEARCH_CONTENT[:2], "stop_reason": "pause_turn",
             "usage": {"input_tokens": 100, "output_tokens": 10, "server_tool_use": {"web_search_requests": 1}}}
    second = {"content": SEARCH_CONTENT[2:], "stop_reason": "end_turn",
              "usage": {"input_tokens": 300, "output_tokens": 40, "server_tool_use": {"web_search_requests": 2}}}
    session = FakeSession([FakeResponse(200, first), FakeResponse(200, second)])
    content, usage = ClaudeClient("k", session=session).create_with_search(
        model="claude-opus-5-5", system="s", user="u", max_uses=6, max_tokens=1000)
    tool = session.requests[0]["body"]["tools"][0]
    assert tool["type"] == "web_search_20250305" and tool["max_uses"] == 6 and tool["user_location"]["country"] == "KR"
    assert session.requests[0]["body"]["output_config"] == {"effort": "medium"}
    resumed = session.requests[1]["body"]["messages"]
    assert resumed[1]["role"] == "assistant" and resumed[1]["content"] == SEARCH_CONTENT[:2]
    assert content == SEARCH_CONTENT and usage == {"input_tokens": 400, "output_tokens": 50, "web_search_requests": 3}


def test_client_retries_overload_and_reports_korean_errors():
    waits = []
    session = FakeSession([FakeResponse(529, {"error": {"message": "Overloaded"}}, {"retry-after": "2"}),
                           FakeResponse(200, ok_body({"ok": True}))])
    assert ClaudeClient("k", session=session, sleep=waits.append).create_json(
        model="m", system="s", user="u", schema={}, max_tokens=10)[0] == {"ok": True} and waits == [2.0]
    for status, message, expected in [(401, "invalid x-api-key", "API 키가 올바르지 않습니다"),
                                      (400, "Your credit balance is too low.", "크레딧 잔액이 부족"),
                                      (400, "web search is not enabled for this organization", "웹 검색이 꺼져")]:
        bad = FakeSession([FakeResponse(status, {"error": {"message": message}})])
        with pytest.raises(ClaudeError, match=expected):
            ClaudeClient("k", session=bad).create_with_search(model="m", system="s", user="u", max_uses=1, max_tokens=10)


def test_client_reports_truncation_and_retries_broken_json():
    with pytest.raises(ClaudeError, match="잘렸습니다"):
        ClaudeClient("k", session=FakeSession([FakeResponse(200, ok_body({}, stop="max_tokens"))])).create_json(
            model="m", system="s", user="u", schema={}, max_tokens=10)
    broken = {"content": [{"type": "text", "text": "{not json"}], "stop_reason": "end_turn",
              "usage": {"input_tokens": 5, "output_tokens": 5}}
    session = FakeSession([FakeResponse(200, broken), FakeResponse(200, ok_body({"x": 1}))])
    result, usage = ClaudeClient("k", session=session).create_json(model="m", system="s", user="u", schema={}, max_tokens=10)
    assert result == {"x": 1} and usage == {"input_tokens": 105, "output_tokens": 55}


# ---------------------------------------------------------------- 저장소
def test_report_store_lifecycle_and_month_cost(tmp_path):
    now = [1000.0]
    store = ReportStore(UserStore(SqliteBackend(str(tmp_path / "r.sqlite3"))), clock=lambda: now[0])
    report_id = store.start("00000001", "회사", "precise", "boss", "sig", [{"id": "A"}])
    assert store.running("00000001")["id"] == report_id and store.latest_done("00000001") is None
    store.finish(report_id, {"summary": []}, [{"id": "A"}, {"id": "E-1"}], {"sentences": []}, {"queries": ["q"]},
                 [{"stage": "보고서 작성"}], 0.5)
    done = store.latest_done("00000001")
    assert done["report"] == {"summary": []} and done["evidence"][1]["id"] == "E-1" and done["research"]["queries"] == ["q"]
    stuck = store.start("00000001", "회사", "basic", "boss", "sig", [])
    now[0] += 21 * 60
    assert store.running("00000001") is None and store.get(stuck)["status"] == "failed"
    assert store.month_cost(done["created_at"][:7]) == 0.5


# ---------------------------------------------------------------- 화면과 권한
def test_admin_generates_report_and_can_print(tmp_path, fake_client):
    app = make_app(tmp_path, fake_client, AI_CLIENT=FakeClaude())
    fake, n = fake_with_report(app)
    admin = signed_in(app)
    page = admin.get(f"/company/{CORP}/report").get_data(as_text=True)
    assert "기업리스크 보고서" in page and "보고서 생성" in page and "이슈 검색(6회)" in page and "예상 $" in page

    assert post(admin, f"/company/{CORP}/report", {"mode": "precise"}).status_code == 302
    page = admin.get(f"/company/{CORP}/report").get_data(as_text=True)
    assert "보고서 인쇄" in page and "window.print()" in page and 'class="print-cover print-only"' in page
    assert "분야별 리스크 수준" in page and 'level-low' in page and "판단 불가" in page
    assert "핵심 요약" in page and "동종업계 비교" in page and "외부환경·경제 이슈" in page
    assert "부록 C. 검색한 뉴스·경제 이슈" in page and "https://news.example/a" in page and "검색어: 테스트전자 뉴스" in page
    assert FAILED_LI in page and "없는 근거 ID: W-R99" in page and "999.9" in page
    assert f"{n - 2}/{n}문장 통과" in page and "외부 이슈 검색 Opus 5.5 검색 3회" in page

    company = admin.get(f"/company/{CORP}").get_data(as_text=True)
    assert "기업리스크 보고서" in company and "리스크 보고서" in company and "문장 검증률 <b>" in company

    record = app.extensions["report_store"].latest_done(CORP)
    md = admin.get(f"/company/{CORP}/report/{record['id']}.md")
    text = md.get_data(as_text=True)
    assert md.status_code == 200 and "attachment" in md.headers["Content-Disposition"]
    assert "# 테스트전자 리스크 보고서" in text and "## 분야별 리스크 수준" in text and "⚠ 검증 실패" in text


def test_members_can_view_but_not_generate(tmp_path, fake_client):
    app = make_app(tmp_path, fake_client, AI_CLIENT=FakeClaude())
    fake, _ = fake_with_report(app)
    post(signed_in(app), f"/company/{CORP}/report", {"mode": "basic"})
    store = app.extensions["user_store"]
    store.create("member1", generate_password_hash("member-pass1"), "회원")
    store.set_status("member1", "approved", "boss")
    member = signed_in(app, "member1", "member-pass1")
    page = member.get(f"/company/{CORP}/report").get_data(as_text=True)
    assert "보고서 인쇄" in page and "보고서 생성" not in page and "실제 비용" not in page
    assert post(member, f"/company/{CORP}/report", {"mode": "basic"}).status_code == 403
    assert member.get("/admin/data").status_code == 403
    assert len([c for c in fake.calls if c["kind"] == "search"]) == 1


def test_generation_guards(tmp_path, fake_client):
    admin = signed_in(make_app(tmp_path, fake_client))
    assert "ANTHROPIC_API_KEY" in admin.get(f"/company/{CORP}/report").get_data(as_text=True)
    post(admin, f"/company/{CORP}/report", {"mode": "precise"})
    assert "설정되지 않았습니다" in admin.get(f"/company/{CORP}/report").get_data(as_text=True)

    fake = FakeClaude()
    admin = signed_in(make_app(tmp_path / "b", fake_client, AI_CLIENT=fake, AI_MONTHLY_BUDGET_USD=0.01))
    post(admin, f"/company/{CORP}/report", {"mode": "precise"})
    assert "예산" in admin.get(f"/company/{CORP}/report").get_data(as_text=True) and not fake.calls

    admin = signed_in(make_app(tmp_path / "c", fake_client, AI_CLIENT=fake, ON_RENDER=True))
    post(admin, f"/company/{CORP}/report", {"mode": "precise"})
    assert not fake.calls
    assert post(admin, f"/company/{CORP}/report", {"mode": "nope"}).status_code == 400


def test_running_job_blocks_duplicates(tmp_path, fake_client):
    fake = FakeClaude()
    app = make_app(tmp_path, fake_client, AI_CLIENT=fake)
    app.extensions["report_store"].start(CORP, "테스트전자", "precise", "boss", "s", [])
    admin = signed_in(app)
    page = admin.get(f"/company/{CORP}/report").get_data(as_text=True)
    assert "작성 중입니다" in page and 'http-equiv="refresh"' in page
    post(admin, f"/company/{CORP}/report", {"mode": "precise"})
    assert "이미 작성하고 있습니다" in admin.get(f"/company/{CORP}/report").get_data(as_text=True) and not fake.calls


def test_failed_run_is_shown_with_spent_cost(tmp_path, fake_client):
    fake = FakeClaude(error=ClaudeError("Claude API 크레딧 잔액이 부족합니다.", {"input_tokens": 2000, "output_tokens": 0}))
    app = make_app(tmp_path, fake_client, AI_CLIENT=fake)
    admin = signed_in(app)
    post(admin, f"/company/{CORP}/report", {"mode": "precise"})
    page = admin.get(f"/company/{CORP}/report").get_data(as_text=True)
    assert "마지막 작성이 실패했습니다" in page and "크레딧 잔액이 부족" in page
    failed = app.extensions["report_store"].history(CORP)[0]
    assert failed["cost_usd"] == pytest.approx((20_000 * 4 + 2_000 * 20) / 1e6 + 0.03 + 2000 * 4 / 1e6)


def test_local_without_login_can_generate(tmp_path, fake_client):
    app = make_app(tmp_path, fake_client, AI_CLIENT=FakeClaude(), SITE_USERS="")
    fake_with_report(app)
    client = app.test_client()
    assert "보고서 생성" in client.get(f"/company/{CORP}/report").get_data(as_text=True)
    post(client, f"/company/{CORP}/report", {"mode": "basic"})
    assert app.extensions["report_store"].latest_done(CORP)["created_by"] == "로컬"


# ---------------------------------------------------------------- 데모 모드
def test_demo_reports_fully_verified_with_industry_macro_and_issues(demo_app):
    client = demo_app.test_client()
    for corp in ("99000001", "99000002", "99000003"):
        page = client.get(f"/company/{corp}/report").get_data(as_text=True)
        assert "미리 작성한 예시 보고서" in page and "100%" in page and FAILED_LI not in page
        assert "보고서 인쇄" in page and "분야별 리스크 수준" in page
    page = client.get("/company/99000002/report").get_data(as_text=True)
    assert "회사는 업종 안에서도 하위권" in page and "가상 기사" in page and "예시 값" in page
    assert "보고서 생성" not in page
    md = client.get("/company/99000002/report/demo.md").get_data(as_text=True)
    assert "새벽건설(가상)" in md and "## 동종업계 비교" in md and "## 외부환경·경제 이슈" in md
    assert "예시 보고서" in client.get("/company/99000002").get_data(as_text=True)
    assert post(client, "/company/99000002/report", {"mode": "precise"}).status_code == 302


def test_report_page_404_for_bad_code(live_app):
    client = live_app.test_client()
    assert client.get("/company/abc/report").status_code == 404
    assert client.get("/company/99999999/report").status_code == 404
    assert client.get(f"/company/{CORP}/report/nope.md").status_code == 404


# ---------------------------------------------------------------- 날짜·신뢰 매체
@pytest.mark.parametrize("raw, expected", [
    ("3 days ago", "2026-12-06"),
    ("1 day ago", "2026-12-08"),
    ("a day ago", "2026-12-08"),
    ("5 hours ago", "2026-12-09"),
    ("yesterday", "2026-12-08"),
    ("2 weeks ago", "2026-11-25 (추정)"),
    ("1 month ago", "2026-11-09 (추정)"),
    ("April 30, 2025", "2025-04-30"),
    ("Nov 2, 2026", "2026-11-02"),
    ("2026-11-02T08:00:00Z", "2026-11-02"),
    ("2026.11.02", "2026-11-02"),
    ("", "표시 없음"),
    ("언젠가", "언젠가"),
])
def test_normalize_date(raw, expected):
    assert rr.normalize_date(raw, "2026-12-09") == expected


def test_source_for_matches_subdomains_only_on_trusted_list():
    from app.news_sources import allowed_domains, source_for
    assert source_for("https://biz.chosun.com/x") == ("조선일보·조선비즈", "종합지")
    assert source_for("https://www.yna.co.kr/view/AKR1") == ("연합뉴스", "통신사")
    assert source_for("https://fakechosun.com/x") is None and source_for(None) is None
    domains = allowed_domains()
    assert "yna.co.kr" in domains and all("://" not in d for d in domains) and len(domains) <= 64


def test_parse_research_converts_relative_dates_and_names_outlets():
    content = [
        {"type": "web_search_tool_result", "content": [
            {"url": "https://www.yna.co.kr/view/1", "title": "연합 기사", "page_age": "3 days ago"}]},
        {"type": "text", "text": "[업종] 수요 감소.", "citations": [
            {"type": "web_search_result_location", "url": "https://www.yna.co.kr/view/1", "title": "연합 기사",
             "cited_text": "수요가 5% 줄었다."}]},
    ]
    issues, _, _ = rr.parse_research(content, "2026-12-09")
    assert issues[0]["date"] == "2026-12-06" and issues[0]["source"] == "연합뉴스 (통신사)"
    lines = rr.issue_blocks(issues)[0].lines
    assert "날짜: 2026-12-06" in lines and "매체: 연합뉴스 (통신사)" in lines


def test_research_is_limited_to_trusted_outlets(live_app):
    fake = FakeClaude(report=good_report(live_app))
    context = {"corp_name": "x", "industry_name": "y", "as_of": "2026-12-09",
               "base_blocks": [b.to_dict() for b in blocks_for(live_app).values()]}
    result = rr.run_report(fake, "basic", context)
    assert "yna.co.kr" in fake.calls[0]["allowed_domains"] and "신뢰 매체" in rr.RESEARCH_SYSTEM
    assert result["research"]["trusted_only"]
    assert "그 문장의 evidence에 넣은 블록 중 하나에 그대로 적혀 있어야 한다" in rr.WRITE_SYSTEM


def test_client_sends_allowed_domains_and_drops_rejected_one():
    rejected = FakeResponse(400, {"error": {"message": "Domain blocked.example is not accessible to our crawler"}})
    ok = {"content": SEARCH_CONTENT, "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1}}
    session = FakeSession([rejected, FakeResponse(200, ok)])
    content, _ = ClaudeClient("k", session=session).create_with_search(
        model="m", system="s", user="u", max_uses=2, max_tokens=10, allowed_domains=["yna.co.kr", "blocked.example"])
    assert session.requests[0]["body"]["tools"][0]["allowed_domains"] == ["yna.co.kr", "blocked.example"]
    assert session.requests[1]["body"]["tools"][0]["allowed_domains"] == ["yna.co.kr"]
    assert content == SEARCH_CONTENT
    other = FakeSession([FakeResponse(400, {"error": {"message": "bad request"}})])
    with pytest.raises(ClaudeError) as exc:
        ClaudeClient("k", session=other).create_with_search(model="m", system="s", user="u", max_uses=2,
                                                            max_tokens=10, allowed_domains=["yna.co.kr"])
    assert exc.value.status == 400 and len(other.requests) == 1


def test_old_reports_show_relative_dates_as_calendar_dates(tmp_path, fake_client):
    app = make_app(tmp_path, fake_client, AI_CLIENT=FakeClaude(), SITE_USERS="")
    store = app.extensions["report_store"]
    report_id = store.start(CORP, "테스트전자", "basic", "로컬", "s", [])
    report = rr.normalize_report({"external": [{"text": "보도가 있음.", "evidence": ["E-1"]}]})
    evidence = [{"id": "E-1", "kind": "이슈", "title": "옛 기사", "url": "https://www.yna.co.kr/1",
                 "lines": ["분류: 업종", "날짜: 2 days ago", "출처: https://www.yna.co.kr/1", '인용: "문장"']}]
    verification = rr.build_verification(rr.flat_sentences(report), {"E-1": evidence[0]}, None)
    store.finish(report_id, report, evidence, verification, {"queries": []}, [], 0.1)
    created = store.get(report_id)["created_at"][:10]
    from datetime import date, timedelta
    expected = (date.fromisoformat(created) - timedelta(days=2)).isoformat()
    page = app.test_client().get(f"/company/{CORP}/report").get_data(as_text=True)
    assert f"날짜: {expected}" in page and "2 days ago" not in page


# ---------------------------------------------------------------- 보고서 목록·최종 의견·삭제
def make_reports(app, names):
    """이름이 다른 회사 보고서를 순서대로 저장(가짜 시계로 등록 시각을 1초씩 늘림)."""
    store = app.extensions["report_store"]
    clock = [1000.0]
    store.clock = lambda: clock[0]
    ids = []
    for name in names:
        clock[0] += 1
        rid = store.start(CORP, name, "precise", "boss", "s", [])
        report = rr.normalize_report({"summary": [{"text": "요약", "evidence": ["G-위험등급"]}],
                                      "ratings": [{"area": "재무", "level": "높음", "reason": "r", "evidence": []}]})
        store.finish(rid, report, [{"id": "G-위험등급", "kind": "등급", "title": "등급", "lines": []}],
                     {"sentences": [], "sentence_total": 4, "sentence_passed": 3, "numbers_total": 0,
                      "numbers_matched": 0, "ai_used": True}, {"queries": []}, [], 0.5)
        ids.append(rid)
    return ids


def test_report_list_sorting_and_titles(tmp_path, fake_client):
    app = make_app(tmp_path, fake_client, AI_CLIENT=FakeClaude())
    make_reports(app, ["하늘상사", "가람전자", "나래식품"])
    admin = signed_in(app)
    assert '<a class="navlink" href="/reports">기업리스크 보고서</a>' in admin.get("/").get_data(as_text=True)

    def titles(sort=None):
        page = admin.get("/reports" + (f"?sort={sort}" if sort else "")).get_data(as_text=True)
        return [t for t in ("하늘상사 리스크 보고서", "가람전자 리스크 보고서", "나래식품 리스크 보고서") if t in page], page

    _, page = titles()
    assert page.index("나래식품 리스크 보고서") < page.index("가람전자 리스크 보고서") < page.index("하늘상사 리스크 보고서")
    _, page = titles("oldest")
    assert page.index("하늘상사") < page.index("가람전자") < page.index("나래식품")
    _, page = titles("name")
    assert page.index("가람전자") < page.index("나래식품") < page.index("하늘상사")
    assert "이름순(가나다)" in page and "75%" in page and "재무 높음" in page and "비어 있음" in page and "$0.50" in page
    assert titles("weird")[1].index("나래식품") < titles("weird")[1].index("하늘상사")  # 모르는 값은 최근순


def test_opinion_edit_and_print(tmp_path, fake_client):
    app = make_app(tmp_path, fake_client, AI_CLIENT=FakeClaude())
    fake_with_report(app)
    admin = signed_in(app)
    post(admin, f"/company/{CORP}/report", {"mode": "basic"})
    rid = app.extensions["report_store"].latest_done(CORP)["id"]

    page = admin.get(f"/reports/{rid}").get_data(as_text=True)
    assert "테스트전자 리스크 보고서" in page and ">Edit<" in page and ">삭제<" in page and "보고서 목록" in page
    assert "보고서 생성" not in page  # 목록에서 연 화면에는 생성 패널 없음
    editing = admin.get(f"/reports/{rid}?edit=1").get_data(as_text=True)
    assert 'name="final_opinion"' in editing and ">저장<" in editing and ">취소<" in editing

    res = post(admin, f"/reports/{rid}/opinion", {"final_opinion": "담보 보강 후 재검토 필요.\r\n둘째 줄"})
    assert res.status_code == 302 and res.headers["Location"].endswith(f"/reports/{rid}#opinion")
    page = admin.get(f"/reports/{rid}").get_data(as_text=True)
    assert "담보 보강 후 재검토 필요.\n둘째 줄" in page and "최종 수정" in page and "boss" in page
    assert "작성함" in admin.get("/reports").get_data(as_text=True)
    md = admin.get(f"/company/{CORP}/report/{rid}.md").get_data(as_text=True)
    assert "담보 보강 후 재검토 필요." in md

    post(admin, f"/reports/{rid}/opinion", {"final_opinion": "x" * 5001})
    assert "5,000자까지" in admin.get(f"/reports/{rid}").get_data(as_text=True)
    post(admin, f"/reports/{rid}/opinion", {"final_opinion": "   "})
    assert app.extensions["report_store"].get(rid)["final_opinion"] is None


def test_delete_keeps_cost_for_budget(tmp_path, fake_client):
    app = make_app(tmp_path, fake_client, AI_CLIENT=FakeClaude())
    rid = make_reports(app, ["가람전자"])[0]
    store = app.extensions["report_store"]
    month = store.get(rid)["created_at"][:7]
    admin = signed_in(app)
    res = post(admin, f"/reports/{rid}/delete")
    assert res.status_code == 302 and res.headers["Location"].endswith("/reports")
    assert "삭제했습니다" in admin.get("/reports").get_data(as_text=True)
    assert "가람전자 리스크 보고서" not in admin.get("/reports").get_data(as_text=True)
    assert admin.get(f"/reports/{rid}").status_code == 404
    assert store.month_cost(month) == 0.5  # 쓴 비용은 이번 달 예산 계산에 남음
    assert store.get(rid)["report"] is None and store.history(CORP) == []
    assert post(admin, f"/reports/{rid}/delete").status_code == 404


def test_members_see_list_but_cannot_edit_or_delete(tmp_path, fake_client):
    app = make_app(tmp_path, fake_client, AI_CLIENT=FakeClaude())
    rid = make_reports(app, ["가람전자"])[0]
    store = app.extensions["user_store"]
    store.create("member1", generate_password_hash("member-pass1"), "회원")
    store.set_status("member1", "approved", "boss")
    member = signed_in(app, "member1", "member-pass1")
    page = member.get("/reports").get_data(as_text=True)
    assert "가람전자 리스크 보고서" in page and "$0.50" not in page
    detail = member.get(f"/reports/{rid}?edit=1").get_data(as_text=True)
    assert ">Edit<" not in detail and ">삭제<" not in detail and 'name="final_opinion"' not in detail
    assert post(member, f"/reports/{rid}/opinion", {"final_opinion": "x"}).status_code == 403
    assert post(member, f"/reports/{rid}/delete").status_code == 403
    assert app.test_client().get("/reports").status_code == 302  # 로그인 전에는 로그인 화면으로


def test_running_report_cannot_be_deleted(tmp_path, fake_client):
    app = make_app(tmp_path, fake_client, AI_CLIENT=FakeClaude())
    store = app.extensions["report_store"]
    rid = store.start(CORP, "테스트전자", "precise", "boss", "s", [])
    assert store.delete(rid) is False and store.get(rid)["status"] == "running"
    assert signed_in(app).get(f"/reports/{rid}").status_code == 404


def test_demo_report_list(demo_app):
    client = demo_app.test_client()
    page = client.get("/reports?sort=name").get_data(as_text=True)
    assert page.index("새벽건설(가상) 리스크 보고서") < page.index("푸른식품(가상) 리스크 보고서") < page.index("한빛정밀(가상) 리스크 보고서")
    assert "/company/99000002/report" in page
    report = client.get("/company/99000002/report").get_data(as_text=True)
    assert "새벽건설(가상) 리스크 보고서" in report and ">Edit<" not in report
