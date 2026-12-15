"""기업리스크 보고서(F4 확장) · 분석 모드(F6) · 이번 분석 검증률(F11)의 핵심 로직입니다.

역할 분담 원칙: 계산과 판정(재무비율, 경보, 위험 등급, 동종업계 비교, 업황 판정)은 코드가 하고,
Claude는 ① 웹에서 비재무 이슈를 찾아 출처를 모으고 ② 근거를 읽고 보고서 문장으로 옮기고
③ 분야별 리스크 수준을 근거와 함께 평가합니다. 위험 등급 점수에는 AI 판단을 넣지 않습니다.

순서
1) 근거 블록 만들기(코드): 회사(C), 재무(F), 경보(W), 위험 등급(G), 공시(D), 동종업계(P), 거시경제(M), 자료 한계(N)
2) 외부 이슈 조사(Claude + 웹 검색): 회사·업종·거시 이슈를 검색하고 인용문을 E 블록으로 만듭니다
3) 보고서 작성(Claude): 정해진 양식으로 문장마다 근거 ID를 답니다
4) 검증: 코드 대조(근거 ID 존재, 문장 숫자가 인용 근거에 그대로 있는지) + 정밀·최고 모드는 AI 독립 검증
"""
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from .claude_client import ClaudeError
from .financials import ITEM_LABELS, RATIO_LABELS, format_number, ratio_text
from .news_sources import TRUSTED_SOURCES, allowed_domains, source_for

REPORT_NAME = "기업리스크 보고서"


def report_title(corp_name: str) -> str:
    """보고서 이름은 '기업명 리스크 보고서'로 통일합니다."""
    return f"{corp_name} 리스크 보고서"
USD_TO_KRW = 1350  # 기획서와 같은 환율 가정

# 100만 토큰당 (입력, 출력) 달러 — 2026년 12월 Claude API 가격표 기준(기획서와 동일)
PRICES = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-fable-5-2": (8.0, 40.0),
}
SEARCH_PRICE = 0.01  # 웹 검색 1회 $10/1,000회
MODEL_LABELS = {"claude-opus-5-5": "Opus 5.5", "claude-sonnet-5-5": "Sonnet 5.5", "claude-fable-5-2": "Fable 5.2"}

MODES = {
    "basic": {"label": "기본", "research_model": "claude-sonnet-5-5", "searches": 4,
              "write_model": "claude-opus-5-5", "verify_model": None,
              "desc": "Sonnet 5.5 이슈 검색(4회) → Opus 5.5 작성 → 코드 검증"},
    "precise": {"label": "정밀", "research_model": "claude-opus-5-5", "searches": 6,
                "write_model": "claude-opus-5-5", "verify_model": "claude-opus-5-5",
                "desc": "Opus 5.5 이슈 검색(6회) → Opus 5.5 작성 → Opus 5.5 독립 검증"},
    "best": {"label": "최고", "research_model": "claude-opus-5-5", "searches": 8,
             "write_model": "claude-fable-5-2", "verify_model": "claude-fable-5-2",
             "desc": "Opus 5.5 이슈 검색(8회) → Fable 5.2 작성 → Fable 5.2 독립 검증"},
}
DEFAULT_MODE = "precise"
RESEARCH_EFFORT, WRITE_EFFORT = "medium", "high"
RESEARCH_MAX_TOKENS, WRITE_MAX_TOKENS, VERIFY_MAX_TOKENS = 16000, 32000, 16000
# 예상 비용 계산용 가정
EST_TOKENS_PER_SEARCH = 15000
EST_RESEARCH_OUTPUT, EST_WRITE_OUTPUT, EST_VERIFY_OUTPUT = 4000, 14000, 7000
EST_ISSUE_CHARS = 4000
CHARS_PER_TOKEN = 1.2  # 한국어 위주 글은 글자 1.2개 ≈ 토큰 1개로 넉넉히 잡음
MAX_ISSUES = 15

SECTIONS = [("summary", "핵심 요약"), ("overview", "기업 개요"), ("financial", "재무 리스크"),
            ("disclosure", "공시·지배구조 리스크"), ("industry", "동종업계 비교"),
            ("external", "외부환경·경제 이슈"), ("to_check", "확인 필요 사항")]
AREAS = ["재무", "공시·지배구조", "업종", "외부환경"]
LEVELS = ["높음", "보통", "낮음", "판단 불가"]
FS_LABELS = {"CFS": "연결재무제표", "OFS": "별도재무제표", "AUDIT": "감사보고서에서 추출한 재무제표"}


# ---------------------------------------------------------------- 1) 근거 블록
@dataclass
class Block:
    id: str
    kind: str          # 회사·재무·경보·등급·공시·업종·거시·이슈·자료
    title: str
    lines: list[str] = field(default_factory=list)
    url: str | None = None

    @property
    def text(self) -> str:
        return "\n".join([self.title, *self.lines])

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.title, "lines": self.lines, "url": self.url}


def _eok(value) -> str:
    return "자료 없음" if value is None else f"{value / 1e8:,.0f}억 원"


def _date(text: str | None) -> str:
    text = (text or "").strip()
    return f"{text[:4]}-{text[4:6]}-{text[6:8]}" if len(text) == 8 and text.isdigit() else (text or "자료 없음")


def _pct(value) -> str:
    return "자료 없음" if value is None else format_number(value, "%")


def company_blocks(overview: dict) -> list[Block]:
    info, analysis, rules, grade = overview["info"], overview["analysis"], overview["rules"], overview["grade"]
    blocks = [Block("C-개요", "회사", f"{info.get('corp_name')} 기업 개요", [
        f"시장 구분: {overview.get('market') or '자료 없음'}",
        f"종목코드: {info.get('stock_code') or '없음(비상장)'}",
        f"대표자: {info.get('ceo_nm') or '자료 없음'}",
        f"업종코드: {info.get('induty_code') or '자료 없음'}",
        f"설립일: {_date(info.get('est_dt'))}",
        f"결산월: {info.get('acc_mt') or '자료 없음'}월",
    ])]

    for year_data in analysis:
        year, fs = year_data["year"], FS_LABELS.get(year_data.get("fs_div"), year_data.get("fs_div") or "")
        for key, (label, unit) in RATIO_LABELS.items():
            value = year_data["ratios"].get(key)
            shown = ratio_text(year_data, key, unit)
            if shown == "—":
                shown = "계산 불가(자료 부족)"
            blocks.append(Block(f"F-{year}-{label.replace(' ', '')}", "재무", f"{year}년 {label} ({fs})",
                                [f"값: {shown}"]))
        for key, label in ITEM_LABELS.items():
            if key == "operating_cash_flow":  # 비율 표의 '영업활동현금흐름(억 원)'과 같은 값이라 한 번만
                continue
            blocks.append(Block(f"F-{year}-{label}", "재무", f"{year}년 {label} ({fs})",
                                [f"값: {_eok(year_data['items'].get(key))}"]))

    for rule in rules:
        lines = [f"판정: {rule.status}", f"기준: {rule.criterion}", f"내용: {rule.detail}"]
        if rule.evidence:
            lines.append("근거 자료: " + ", ".join(e.get("label", "") for e in rule.evidence))
        if rule.immediate_danger:
            lines.append("즉시 위험 항목")
        blocks.append(Block(f"W-{rule.rule_id}", "경보", f"조기경보 점검 — [{rule.category}] {rule.title}", lines))

    financial = overview.get("financial") or {}
    view = financial.get("view") or {}
    for q in view.get("quarters") or []:
        if not q.get("values"):
            continue
        from .savings import FIELDS
        ind = q.get("industry") or {}
        lines = []
        for key, (name, unit) in FIELDS.items():
            v = q["values"].get(key)
            med = (ind.get(key) or {}).get("median")
            text = "자료 없음" if v is None else (f"{v:,.2f}%" if unit == "%" else f"{v:,.0f}억 원")
            lines.append(f"{name}: {text}" + (f" (업계 중앙값 {med:,.2f}%)" if med is not None else ""))
        ym = q["ym"]
        blocks.append(Block(f"S-{ym}", "재무", f"{ym[:4]}년 {int(ym[4:])}월말 저축은행 건전성 지표 ({view.get('source')})",
                            lines))

    z = grade.get("z_score")
    if grade.get("model") in ("savings", "excluded"):
        blocks.append(Block("G-위험등급", "등급", "이 사이트의 위험 등급 (공개정보 기반 참고 지표, 금융당국 경영실태평가가 아님)", [
            f"등급: {grade['label']}" + ("" if grade.get("model") == "excluded" else f" (4단계 중 {grade['level']}단계, 점수 {grade['score']}점)"),
            "금융회사라 일반 기업 재무 규칙(R1~R5)과 Altman Z''-Score를 쓰지 않음",
            "저축은행은 BIS 비율·고정이하여신비율·연체율·수익성·유동성비율(S1~S5)과 공시 경보로 판정"
            if grade.get("model") == "savings" else "저축은행 외 금융회사는 전용 지표가 아직 없어 등급을 매기지 않고 공시 경보만 봄",
            f"점검한 규칙: {grade.get('checked')}/{grade.get('total_rules')}개",
            *[f"주요 근거: {reason}" for reason in grade.get("reasons", [])],
        ]))
    else:
        blocks.append(Block("G-위험등급", "등급", "이 사이트의 위험 등급 (공개정보 기반 참고 지표, 은행 신용위험평가 등급이 아님)", [
            f"등급: {grade['label']} (4단계 중 {grade['level']}단계)",
            f"점수: {grade['score']}점 (경고 3점·주의 1점, Altman Z''-Score 위험 구간 3점·회색 구간 1점)",
            f"Altman Z''-Score: {'계산 불가' if z is None else f'{z:.2f}'} ({grade.get('z_zone') or '자료 없음'})",
            f"점검한 규칙: {grade.get('checked')}/{grade.get('total_rules')}개",
            "비재무·외부환경 요소는 이 등급 점수에 넣지 않음",
            *[f"주요 근거: {reason}" for reason in grade.get("reasons", [])],
            *([overview["backtest_note"]] if overview.get("backtest_note") else []),
        ]))

    for filing in overview.get("filings", [])[:60]:
        blocks.append(Block(f"D-{filing['rcept_no']}", "공시", f"{filing['date']} 공시: {filing['title']}",
                            [f"제출인: {filing.get('filer') or '자료 없음'}"], filing.get("url")))

    limits = []
    for year_data in analysis:
        limits += [f"{year_data['year']}년: {note}" for note in year_data.get("notes", [])]
    limits += overview.get("errors", [])
    if not analysis and financial:
        limits.append("금융회사라 일반 기업 재무 분석을 하지 않음")
    elif not analysis:
        limits.append("DART에서 재무제표를 찾지 못함")
    if limits:
        blocks.append(Block("N-자료한계", "자료", "자료 한계와 주의 사항", limits))
    return blocks


def industry_blocks(comparison: dict | None) -> list[Block]:
    if not comparison or comparison.get("status") != "ok":
        reason = (comparison or {}).get("reason", "동종업계 비교 자료 없음")
        return [Block("P-업종", "업종", "동종업계 비교 — 비교하지 못함",
                      [f"업종: {(comparison or {}).get('industry_name', '자료 없음')}", f"사유: {reason}"])]
    c, year = comparison, comparison["year"]
    blocks = [Block("P-업종개요", "업종", f"{year}년 동종업계 비교 대상", [
        f"비교 그룹: {c['group_label']} (업종코드 {c['group']}로 시작하는 상장사)",
        f"비교 기업 수: {c['n']}곳 (회사 제외)",
        f"자료: {year}년 사업보고서, DART 다중회사 주요계정(연결 우선, 없으면 별도)",
        "상장사만 비교함" + (" · 데모용 가상 기업" if c.get("demo") else ""),
    ])]
    for key, m in c["metrics"].items():
        lines = [f"회사: {_pct(m['company'])}", f"업종 중앙값: {_pct(m['median'])}",
                 f"업종 사분위(25%·50%·75%): {_pct(m['q1'])} · {_pct(m['median'])} · {_pct(m['q3'])}",
                 "높을수록 나쁜 지표" if m["higher_is_worse"] else "낮을수록 나쁜 지표"]
        if m["rank"]:
            lines.append(f"업종 내 위치: 나쁜 순 {m['rank']}위/{m['of']}개사 — {m['position']}")
        else:
            lines.append(f"업종 내 위치: {m['position']}")
        blocks.append(Block(f"P-{m['label'].replace(' ', '')}", "업종", f"{year}년 동종업계 비교 — {m['label']}", lines))
    s = c["shares"]
    blocks.append(Block("P-업황", "업종", f"{year}년 업황 판정 (코드 규칙)", [
        f"업황 판정: {c['condition']} ({c['condition_reason']})",
        f"영업적자 기업 비율: {_pct(s['op_loss'])}",
        f"당기순손실 기업 비율: {_pct(s['net_loss'])}",
        f"매출 감소 기업 비율: {_pct(s['revenue_decline'])}",
        f"부채비율 400% 초과 기업 비율: {_pct(s['debt_over_400'])}",
        f"자본잠식 기업 비율: {_pct(s['impaired'])}",
        "판정 기준: 부진 = 영업이익률 중앙값 0% 미만 또는 적자 기업 40% 이상 또는 매출액 증가율 중앙값 -10% 이하, "
        "둔화 = 매출액 증가율 중앙값 0% 미만 또는 적자 기업 25% 이상",
    ]))
    blocks.append(Block("P-회사위치", "업종", f"{year}년 회사 대 업종 판정 (코드 규칙)", [
        f"판정: {c['position']}",
        f"업종 하위 25%에 든 지표: {c['weak_count']}개/{c['measured']}개",
    ]))
    return blocks


def macro_blocks(macro: dict | None) -> list[Block]:
    if not macro or macro.get("status") != "ok":
        return [Block("M-거시", "거시", "거시경제 지표 — 가져오지 못함",
                      [f"사유: {(macro or {}).get('reason', '자료 없음')}"])]
    blocks = []
    for i, item in enumerate(macro["items"], 1):
        blocks.append(Block(f"M-{i}", "거시", f"거시경제 지표: {item['name']}", [
            f"값: {item['value']} {item['unit']}".rstrip(), f"기준 시점: {item['time']}",
            "출처: 한국은행 ECOS 100대 통계지표" + (" (데모 예시 값)" if macro.get("demo") else ""),
        ]))
    return blocks


def issue_blocks(issues: list[dict]) -> list[Block]:
    if not issues:
        return [Block("E-없음", "이슈", "외부 이슈 검색 결과", ["찾은 이슈 없음 또는 검색하지 않음"])]
    blocks = []
    for i, issue in enumerate(issues[:MAX_ISSUES], 1):
        lines = [f"분류: {issue.get('scope') or '미분류'}", f"날짜: {issue.get('date') or '표시 없음'}"]
        if issue.get("source"):
            lines.append(f"매체: {issue['source']}")
        lines.append(f"출처: {issue.get('url') or '가상 예시(링크 없음)'}")
        lines += [f"인용: \"{q}\"" for q in issue.get("quotes", [])]
        blocks.append(Block(f"E-{i}", "이슈", issue.get("title") or "제목 없음", lines, issue.get("url")))
    return blocks


def build_blocks(overview, comparison=None, macro=None, issues=None) -> list[Block]:
    return (company_blocks(overview) + industry_blocks(comparison) + macro_blocks(macro)
            + issue_blocks(issues or []))


def blocks_prompt(blocks: list[Block]) -> str:
    return "\n\n".join(f"[{b.id}] {b.text}" for b in blocks)


# ---------------------------------------------------------------- 기사 날짜를 연도-월-일로
_REL = re.compile(r"^(?:(\d+)|an?|one)\s+(minute|hour|day|week|month|year)s?\s+ago$")
_REL_DAYS = {"minute": 0, "hour": 0, "day": 1, "week": 7, "month": 30, "year": 365}
_DATE_FORMATS = ["%Y-%m-%d", "%Y.%m.%d", "%Y/%m/%d", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y",
                 "%Y년 %m월 %d일", "%Y. %m. %d."]


def _as_date(value) -> date:
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return date.today()


def normalize_date(text: str | None, base) -> str:
    """검색 결과의 날짜(page_age)를 '2026-11-02' 형태로 바꿉니다.
    '3 days ago'처럼 상대 날짜는 보고서 작성일(base)에서 거꾸로 셉니다. 주·달·년 단위는 정확하지 않아 '(추정)'을 붙입니다."""
    raw = (text or "").strip()
    if not raw:
        return "표시 없음"
    lowered = raw.lower().replace(".", "") if "ago" in raw.lower() else raw.lower()
    base_date = _as_date(base)
    if lowered in ("today", "just now"):
        return base_date.isoformat()
    if lowered == "yesterday":
        return (base_date - timedelta(days=1)).isoformat()
    m = _REL.match(lowered)
    if m:
        n = int(m.group(1)) if m.group(1) else 1
        unit = m.group(2)
        day = base_date - timedelta(days=n * _REL_DAYS[unit])
        return day.isoformat() + (" (추정)" if unit in ("week", "month", "year") else "")
    head = raw.split("T")[0] if re.match(r"^\d{4}-\d{2}-\d{2}T", raw) else raw
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(head.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return raw  # 알 수 없는 형식은 그대로


def normalize_issue_lines(lines: list[str], base) -> list[str]:
    """예전에 저장된 보고서의 '날짜: 3 days ago' 줄을 화면에 보일 때 연도-월-일로 바꿉니다."""
    return [f"날짜: {normalize_date(line[4:], base)}" if line.startswith("날짜: ") and "ago" in line.lower() else line
            for line in lines]


# ---------------------------------------------------------------- 2) 외부 이슈 조사(웹 검색)
RESEARCH_SYSTEM = """너는 은행 기업여신 심사역을 돕는 조사 보조자다. 웹 검색으로 이 회사의 신용위험에 영향을 줄 수 있는
최근 12개월의 비재무·외부환경 이슈를 찾는다.

조사 범위
- [기업] 회사 이름으로 찾은 최근 뉴스: 수주·계약, 소송·제재·사고, 경영권·최대주주, 자금조달·차입, 신용등급 변동, 구조조정
- [업종] 이 회사가 속한 업종의 업황: 수요·가격·원가·규제·정책
- [거시] 이 업종에 영향이 큰 금리·환율·원자재·경기 이슈

규칙
- 검색 결과에서 확인한 사실만 쓰고, 모든 사실에 출처를 인용한다. 추측·전망을 지어내지 않는다.
- 이슈마다 한 문단으로 쓰고, 문단 맨 앞에 [기업] [업종] [거시] 중 하나를 붙인다. 날짜를 함께 쓴다.
- 검색 범위는 통신사·주요 경제지·종합지·방송·공공기관·신용평가사 같은 신뢰 매체로 제한되어 있다.
  그 안에서도 공식 기관·신용평가사·통신사 기사를 우선한다. 같은 이름의 다른 회사 기사와 섞지 않는다.
- 찾은 이슈가 없으면 없다고 쓴다."""


def research_user_prompt(corp_name, stock_code, industry_name, as_of) -> str:
    return (f"회사: {corp_name}" + (f" (종목코드 {stock_code})" if stock_code else " (비상장)") +
            f"\n업종: {industry_name}\n기준일: {as_of}\n\n위 회사와 업종의 최근 12개월 이슈를 조사하라.")


_SCOPE_TAG = re.compile(r"\[(기업|업종|거시)\]")


def parse_research(content: list[dict], as_of=None) -> tuple[list[dict], list[str], str]:
    """웹 검색 응답에서 (이슈 목록, 검색어 목록, 조사 글) 을 꺼냅니다.
    이슈의 근거는 Claude가 쓴 요약이 아니라 웹 페이지에서 그대로 인용된 문장(cited_text)입니다.
    날짜는 연도-월-일로 바꾸고(as_of 기준), 신뢰 매체 목록에 있으면 매체 이름을 붙입니다."""
    base = as_of or date.today()
    results, queries, issues, order, text_parts = {}, [], {}, [], []
    scope = None
    for block in content:
        kind = block.get("type")
        if kind == "server_tool_use" and block.get("name") == "web_search":
            query = (block.get("input") or {}).get("query")
            if query:
                queries.append(query)
        elif kind == "web_search_tool_result" and isinstance(block.get("content"), list):
            for r in block["content"]:
                if r.get("url"):
                    results[r["url"]] = {"title": r.get("title"), "date": r.get("page_age")}
        elif kind == "text":
            text = block.get("text", "")
            text_parts.append(text)
            tags = _SCOPE_TAG.findall(text)
            if tags:
                scope = tags[-1]
            for cite in block.get("citations") or []:
                if cite.get("type") != "web_search_result_location" or not cite.get("url"):
                    continue
                url = cite["url"]
                if url not in issues:
                    meta = results.get(url, {})
                    source = source_for(url)
                    issues[url] = {"title": cite.get("title") or meta.get("title") or url, "url": url,
                                   "date": normalize_date(meta.get("date"), base), "scope": scope, "quotes": [],
                                   "source": f"{source[0]} ({source[1]})" if source else None}
                    order.append(url)
                quote = re.sub(r"\s+", " ", cite.get("cited_text") or "").strip()
                if quote and quote not in issues[url]["quotes"] and len(issues[url]["quotes"]) < 4:
                    issues[url]["quotes"].append(quote)
    found = [issues[u] for u in order if issues[u]["quotes"]][:MAX_ISSUES]
    return found, queries, "".join(text_parts).strip()


# ---------------------------------------------------------------- 3) 보고서 작성
WRITE_SYSTEM = f"""너는 은행 기업여신 심사역을 돕는 보조자다. 근거 블록을 읽고 '{REPORT_NAME}' 초안을 쓴다.

규칙
1. 사용자가 준 근거 블록에 있는 내용만 쓴다. 블록에 없는 사실·수치·업계 상황·추정은 쓰지 않는다.
2. 모든 문장의 evidence 배열에 그 문장을 뒷받침하는 근거 ID(대괄호 안 글자, 예: F-2025-부채비율)를 1개 이상 넣는다. 문장 본문(text)에는 ID를 쓰지 않는다.
3. 수치는 근거 블록에 적힌 표기 그대로 옮긴다. 반올림·단위 변환·새 계산(증감액, 증감률, 합계, 개수 세기)을 하지 않는다.
   문장에 쓴 모든 숫자(연도, '12개월', '3회', '2년 연속' 같은 기간·횟수 포함)는 그 문장의 evidence에 넣은 블록 중 하나에 그대로 적혀 있어야 한다.
   숫자가 적힌 블록을 evidence에 넣을 수 없으면 그 숫자를 빼고 쓴다. '확인 필요 사항'에서도 같다.
4. 외부 이슈(E 블록)는 '인용' 문장에 있는 내용만 쓰고, 출처가 언론 보도임을 드러낸다(예: '~라는 보도가 있음').
5. 대출·투자 가부, 신용등급, 최종 의견은 쓰지 않는다. '부실징후기업' 같은 법률 용어를 쓰지 않는다. 등급은 '이 사이트의 위험 등급'이라고 부른다.
6. 심사 보고서 문체(~임, ~함, ~됨)로 간결하게 쓴다. 한 문장에는 한 가지 사실만 담는다.

섹션
- summary(핵심 요약): 3~5문장. 가장 중요한 리스크와 그 원인이 회사 고유인지 업황인지.
- overview(기업 개요): 2~3문장. 기본 정보와 이 사이트의 위험 등급.
- financial(재무 리스크): 4~8문장. 안정성·수익성·현금흐름·추이(F 블록, W-R1~W-R5).
- disclosure(공시·지배구조 리스크): '경고'·'주의' 경보마다 1~2문장(W-R6~W-R11, D 블록). 없으면 없다고 1문장.
- industry(동종업계 비교): 3~5문장. 회사 지표와 업종 중앙값·위치를 비교하고, P-업황·P-회사위치 판정을 근거로 업황 영향인지 회사 고유 요인인지 쓴다. 비교하지 못했으면 사유를 쓴다.
- external(외부환경·경제 이슈): 3~6문장. 거시경제 지표(M 블록)와 외부 이슈(E 블록) 중 이 회사의 상환능력에 영향이 있는 것.
- to_check(확인 필요 사항): 3~6문장. 심사역이 회사에 추가로 확인할 사항을 '~ 확인 필요' 형태로 쓴다.

ratings(분야별 리스크 수준): 재무, 공시·지배구조, 업종, 외부환경 네 분야를 하나씩 평가한다.
- level은 높음/보통/낮음/판단 불가 중 하나. 근거가 부족하면 '판단 불가'.
- reason은 1~2문장, evidence에 근거 ID. 재무는 F·W-R1~R5, 공시·지배구조는 W-R6~R11·D, 업종은 P, 외부환경은 M·E 블록 기준."""


def _sentence_schema() -> dict:
    return {"type": "object", "additionalProperties": False, "required": ["text", "evidence"],
            "properties": {"text": {"type": "string"}, "evidence": {"type": "array", "items": {"type": "string"}}}}


REPORT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": [key for key, _ in SECTIONS] + ["ratings"],
    "properties": {
        **{key: {"type": "array", "items": _sentence_schema()} for key, _ in SECTIONS},
        "ratings": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["area", "level", "reason", "evidence"],
            "properties": {"area": {"type": "string", "enum": AREAS}, "level": {"type": "string", "enum": LEVELS},
                           "reason": {"type": "string"}, "evidence": {"type": "array", "items": {"type": "string"}}}}},
    },
}


def write_user_prompt(corp_name: str, as_of: str, blocks: list[Block]) -> str:
    return (f"회사: {corp_name}\n기준일: {as_of}\n\n아래 근거 블록만 사용해 {REPORT_NAME}를 작성하라.\n\n"
            f"{blocks_prompt(blocks)}")


_ID_IN_TEXT = re.compile(r"\s*\[[A-Z]-[^\]]*\]")


def _clean(text) -> str:
    return _ID_IN_TEXT.sub("", str(text or "")).strip()


def _ids(values) -> list[str]:
    return list(dict.fromkeys(str(e).strip().strip("[]") for e in values or [] if str(e).strip()))


def normalize_report(raw: dict) -> dict:
    """AI 답을 정리합니다: 본문에 섞인 [ID] 제거, 빈 문장 제거, 근거 ID 중복 제거, 분야 평가 4개로 맞춤."""
    report = {}
    for key, _ in SECTIONS:
        report[key] = [{"text": _clean(item.get("text")), "evidence": _ids(item.get("evidence"))}
                       for item in raw.get(key) or [] if _clean(item.get("text"))]
    by_area = {}
    for item in raw.get("ratings") or []:
        area = item.get("area")
        if area in AREAS and area not in by_area:
            level = item.get("level") if item.get("level") in LEVELS else "판단 불가"
            by_area[area] = {"area": area, "level": level, "reason": _clean(item.get("reason")),
                             "evidence": _ids(item.get("evidence"))}
    report["ratings"] = [by_area.get(a) or {"area": a, "level": "판단 불가", "reason": "평가하지 않음", "evidence": []}
                         for a in AREAS]
    return report


def flat_sentences(report: dict) -> list[dict]:
    """검증 단위(문장) 목록. 분야별 평가도 '분야 리스크 수준: 이유' 문장으로 함께 검증합니다."""
    out = []
    for key, title in SECTIONS:
        if key == "to_check":
            for rating in report.get("ratings", []):
                out.append({"index": len(out), "section": "ratings", "section_title": "분야별 리스크 수준",
                            "text": f"{rating['area']} 리스크 {rating['level']}: {rating['reason']}",
                            "evidence": rating["evidence"], "area": rating["area"], "level": rating["level"]})
        for sentence in report.get(key, []):
            out.append({"index": len(out), "section": key, "section_title": title, **sentence})
    return out


# ---------------------------------------------------------------- 4) 검증
_NUM = re.compile(r"(?<![0-9A-Za-z.])-?\d[\d,]*(?:\.\d+)?")
_LEVEL_PREFIX = re.compile(r"^.+? 리스크 (높음|보통|낮음|판단 불가): ")


def numbers_in(text: str) -> list[Decimal]:
    text = text.replace("−", "-").replace("–", "-")
    found = []
    for token in _NUM.findall(text):
        try:
            found.append(Decimal(token.replace(",", "").rstrip(".")))
        except InvalidOperation:
            continue
    return found


def code_check(sentence: dict, blocks_by_id: dict[str, dict]) -> dict:
    reasons = []
    cited = [blocks_by_id[e] for e in sentence["evidence"] if e in blocks_by_id]
    unknown = [e for e in sentence["evidence"] if e not in blocks_by_id]
    if not sentence["evidence"]:
        if sentence.get("level") == "판단 불가":
            return {"ok": True, "reasons": [], "numbers_total": 0, "numbers_matched": 0}
        reasons.append("근거 ID가 없음")
    if unknown:
        reasons.append("없는 근거 ID: " + ", ".join(unknown))
    allowed = set()
    for block in cited:
        allowed.update(numbers_in("\n".join([block["title"], *block["lines"]])))
    numbers = numbers_in(_LEVEL_PREFIX.sub("", sentence["text"]))
    missing = [n for n in numbers if n not in allowed]
    if missing:
        reasons.append("인용한 근거에 없는 수치: " + ", ".join(format(n, "f") for n in missing))
    return {"ok": not reasons, "reasons": reasons, "numbers_total": len(numbers),
            "numbers_matched": len(numbers) - len(missing)}


VERIFY_SYSTEM = """너는 여신 리스크 보고서의 독립 검증자다. 보고서를 쓴 사람이 아니다.
각 문장을 그 문장이 인용한 근거 블록과만 대조해 판정한다.
- pass: 문장의 모든 내용(사실, 수치, 방향, 기간, 출처 성격)이 인용한 근거로 뒷받침됨
- fail: 근거에 없는 내용이 있거나, 수치·연도·방향(증가/감소)이 틀리거나, 근거보다 과장·단정하거나, 인용한 근거가 문장과 무관함
'분야별 리스크 수준' 문장은 인용한 근거에 비추어 그 수준(높음/보통/낮음/판단 불가)이 무리 없는 평가인지도 본다.
'확인 필요' 문장은 확인이 필요한 이유가 근거와 맞으면 pass다.
reason에는 판정 이유를 한국어 한 문장으로 쓴다. 모든 문장(index)에 대해 빠짐없이 답한다."""

VERIFY_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["results"], "properties": {
    "results": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["index", "verdict", "reason"],
        "properties": {"index": {"type": "integer"}, "verdict": {"type": "string", "enum": ["pass", "fail"]},
                       "reason": {"type": "string"}}}}}}


def verify_user_prompt(sentences: list[dict], blocks_by_id: dict[str, dict]) -> str:
    cited_ids = list(dict.fromkeys(e for s in sentences for e in s["evidence"] if e in blocks_by_id))
    lines = ["# 검증할 문장"]
    for s in sentences:
        lines.append(f"{s['index']}. ({s['section_title']}) {s['text']}  — 인용: {', '.join(s['evidence']) or '없음'}")
    lines.append("\n# 인용된 근거 블록")
    for block_id in cited_ids:
        block = blocks_by_id[block_id]
        lines.append(f"[{block_id}] " + "\n".join([block["title"], *block["lines"]]))
    return "\n".join(lines)


def build_verification(sentences: list[dict], blocks_by_id: dict[str, dict], ai_results: list[dict] | None) -> dict:
    ai_by_index = {r.get("index"): r for r in ai_results or []}
    rows, passed, num_total, num_matched = [], 0, 0, 0
    for s in sentences:
        code = code_check(s, blocks_by_id)
        num_total += code["numbers_total"]
        num_matched += code["numbers_matched"]
        row = {"index": s["index"], "code_ok": code["ok"], "code_reasons": code["reasons"],
               "ai_verdict": None, "ai_reason": ""}
        if ai_results is not None:
            ai = ai_by_index.get(s["index"])
            row["ai_verdict"] = ai.get("verdict") if ai else "fail"
            row["ai_reason"] = (ai.get("reason") or "") if ai else "독립 검증 응답에 이 문장이 없음"
        row["ok"] = code["ok"] and (row["ai_verdict"] in (None, "pass"))
        passed += row["ok"]
        rows.append(row)
    return {"sentences": rows, "sentence_total": len(sentences), "sentence_passed": passed,
            "numbers_total": num_total, "numbers_matched": num_matched, "ai_used": ai_results is not None}


def rate(part: int, whole: int) -> int | None:
    return None if not whole else round(part * 100 / whole)


def fmt_rate(part: int, whole: int) -> str:
    value = rate(part, whole)
    return "해당 없음" if value is None else f"{value}% ({part}/{whole})"


# ---------------------------------------------------------------- 비용
def cost_usd(model: str, usage: dict) -> float:
    price_in, price_out = PRICES[model]
    return ((usage.get("input_tokens", 0) * price_in + usage.get("output_tokens", 0) * price_out) / 1_000_000
            + usage.get("web_search_requests", 0) * SEARCH_PRICE)


def estimate(blocks: list[Block], corp_name: str = "", as_of: str = "") -> dict:
    """모드별 예상 비용(달러). 입력 토큰은 글자 수로, 검색 결과는 검색 1회당 토큰 수로 어림합니다."""
    write_in = int((len(WRITE_SYSTEM) + len(write_user_prompt(corp_name, as_of, blocks)) + EST_ISSUE_CHARS)
                   / CHARS_PER_TOKEN)
    verify_in = int(len(VERIFY_SYSTEM) / CHARS_PER_TOKEN) + write_in // 2 + 3000
    out = {}
    for key, mode in MODES.items():
        usd = cost_usd(mode["research_model"], {
            "input_tokens": 2000 + mode["searches"] * EST_TOKENS_PER_SEARCH, "output_tokens": EST_RESEARCH_OUTPUT,
            "web_search_requests": mode["searches"]})
        usd += cost_usd(mode["write_model"], {"input_tokens": write_in, "output_tokens": EST_WRITE_OUTPUT})
        if mode["verify_model"]:
            usd += cost_usd(mode["verify_model"], {"input_tokens": verify_in, "output_tokens": EST_VERIFY_OUTPUT})
        out[key] = round(usd, 2)
    return out


def krw(usd: float | None) -> str:
    return "—" if usd is None else f"약 {usd * USD_TO_KRW:,.0f}원"


# ---------------------------------------------------------------- 실행
class ReportRunError(Exception):
    def __init__(self, message: str, stages: list[dict]):
        super().__init__(message)
        self.stages = stages


def _stage(name: str, model: str, usage: dict) -> dict:
    return {"stage": name, "model": model, "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0), "searches": usage.get("web_search_requests", 0),
            "cost_usd": round(cost_usd(model, usage), 4)}


def run_report(client, mode_key: str, context: dict) -> dict:
    """이슈 조사 → 작성 → 검증. context: corp_name, stock_code, industry_name, as_of, base_blocks(dict 목록).
    실패하면 그때까지 쓴 비용과 함께 ReportRunError."""
    mode = MODES[mode_key]
    stages, current_model = [], mode["research_model"]
    try:
        content, usage = client.create_with_search(
            model=mode["research_model"], system=RESEARCH_SYSTEM,
            user=research_user_prompt(context["corp_name"], context.get("stock_code"), context["industry_name"],
                                      context["as_of"]),
            max_uses=mode["searches"], max_tokens=RESEARCH_MAX_TOKENS, effort=RESEARCH_EFFORT,
            allowed_domains=allowed_domains())
        stages.append(_stage("외부 이슈 검색", mode["research_model"], usage))
        issues, queries, research_text = parse_research(content, context["as_of"])

        blocks = [Block(b["id"], b["kind"], b["title"], b["lines"], b.get("url")) for b in context["base_blocks"]]
        blocks = [b for b in blocks if b.kind != "이슈"] + issue_blocks(issues)
        blocks_by_id = {b.id: b.to_dict() for b in blocks}

        current_model = mode["write_model"]
        raw, usage = client.create_json(model=mode["write_model"], system=WRITE_SYSTEM,
                                        user=write_user_prompt(context["corp_name"], context["as_of"], blocks),
                                        schema=REPORT_SCHEMA, max_tokens=WRITE_MAX_TOKENS, effort=WRITE_EFFORT)
        stages.append(_stage("보고서 작성", mode["write_model"], usage))
        report = normalize_report(raw)
        sentences = flat_sentences(report)
        if not any(s["section"] != "ratings" for s in sentences):
            raise ReportRunError("보고서에 문장이 하나도 없습니다.", stages)

        ai_results = None
        if mode["verify_model"]:
            current_model = mode["verify_model"]
            result, usage = client.create_json(model=mode["verify_model"], system=VERIFY_SYSTEM,
                                               user=verify_user_prompt(sentences, blocks_by_id), schema=VERIFY_SCHEMA,
                                               max_tokens=VERIFY_MAX_TOKENS, effort=WRITE_EFFORT)
            stages.append(_stage("독립 검증", mode["verify_model"], usage))
            ai_results = result.get("results", [])
    except ClaudeError as exc:
        if exc.usage and any(exc.usage.get(k) for k in ("input_tokens", "output_tokens", "web_search_requests")):
            stages.append(_stage("실패한 호출", current_model, exc.usage))
        raise ReportRunError(str(exc), stages) from exc

    return {"report": report, "evidence": list(blocks_by_id.values()),
            "verification": build_verification(sentences, blocks_by_id, ai_results),
            "research": {"queries": queries, "issue_count": len(issues), "notes": research_text[:6000],
                         "trusted_only": True, "trusted_count": len(TRUSTED_SOURCES)},
            "stages": stages, "cost_usd": round(sum(s["cost_usd"] for s in stages), 4)}


# ---------------------------------------------------------------- 내보내기
def to_markdown(record: dict) -> str:
    report, verification = record["report"], record["verification"]
    blocks_by_id = {b["id"]: b for b in record["evidence"]}
    status = {row["index"]: row for row in verification["sentences"]}
    mode = MODES.get(record["mode"], {}).get("label", "예시" if record["mode"] == "demo" else record["mode"])
    lines = [f"# {report_title(record['corp_name'])}", "",
             f"- 작성: {record['finished_at'] or record['created_at']} · 분석 모드: {mode}"
             + (f" · 작성자: {record['created_by']}" if record.get("created_by") else ""),
             f"- 문장 검증률: {fmt_rate(verification['sentence_passed'], verification['sentence_total'])} · "
             f"수치 일치율: {fmt_rate(verification['numbers_matched'], verification['numbers_total'])}",
             "- 공개정보 기반 AI 초안이며 여신 판단을 대신하지 않습니다. 이 사이트의 위험 등급은 은행 신용위험평가 등급이 아닙니다.", ""]
    used, current = [], None
    for sentence in flat_sentences(report):
        if sentence["section"] != current:
            current = sentence["section"]
            lines += ["", f"## {sentence['section_title']}", ""]
        mark = "" if status.get(sentence["index"], {}).get("ok") else " ⚠ 검증 실패"
        lines.append(f"- {sentence['text']} [{', '.join(sentence['evidence'])}]{mark}")
        used += sentence["evidence"]
    opinion = (record.get("final_opinion") or "").strip()
    lines += ["", "## 최종 의견 (심사역 작성)", "", opinion or "(비워 둠)"]
    if opinion and record.get("opinion_updated_at"):
        lines += ["", f"_최종 수정: {record['opinion_updated_at']} · {record.get('opinion_updated_by') or ''}_"]
    lines += ["", "## 출처", ""]
    for block_id in dict.fromkeys(used):
        block = blocks_by_id.get(block_id)
        if block:
            detail = " / ".join(normalize_issue_lines(block["lines"], record.get("created_at")))
            lines.append(f"- [{block_id}] {block['title']} — {detail}")
    return "\n".join(lines) + "\n"
