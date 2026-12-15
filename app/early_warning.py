"""조기경보 규칙 11개(F3)와 위험 등급(F10)을 계산하는 파일입니다.

모든 판정은 정해진 규칙대로 코드가 합니다. 같은 데이터를 넣으면 언제나 같은 결과가 나옵니다.
기준값은 기획서의 '조기경보 규칙' 표에 적힌 초기값이며, 백테스트로 조정할 예정입니다.

규칙 목록
  재무  R1 자본잠식  R2 이자보상배율 1 미만  R3 부채비율  R4 영업활동현금흐름 음수  R5 매출 급감
  공시  R6 감사의견·계속기업·감사인 교체  R7 최대주주 변경  R8 잦은 자금조달  R9 부실 이벤트  R10 정기보고서 지연
  사업자 R11 휴업·폐업
"""
from dataclasses import dataclass, field
from datetime import date, timedelta

WARN, CAUTION, OK, UNKNOWN = "경고", "주의", "정상", "확인 불가"
# 등급 규칙을 바꿀 때마다 올립니다. 관심기업 모니터링은 규칙이 바뀐 날의 변화를 '알림'으로 올리지 않고 기준만 새로 잡습니다.
RULES_VERSION = "2026-12-14"
POINTS = {WARN: 3, CAUTION: 1}


@dataclass
class RuleResult:
    rule_id: str
    category: str            # 재무 / 공시 / 사업자
    title: str
    criterion: str           # 판정 기준 (화면에 그대로 보여 줌)
    status: str = OK
    detail: str = ""         # 이번 회사에서 왜 이렇게 판정했는지
    evidence: list[dict] = field(default_factory=list)  # [{"label": ..., "url": ...}]
    immediate_danger: bool = False  # True면 점수와 상관없이 '위험' 등급

    @property
    def points(self) -> int:
        return POINTS.get(self.status, 0)


# ---------------------------------------------------------------- 도움 함수
def _fs_label(year_data: dict) -> str:
    kind = {"CFS": "연결재무제표", "AUDIT": "감사보고서(추출) 재무제표"}.get(year_data["fs_div"], "별도재무제표")
    return f"{year_data['year']}년 {kind}"


def _fs_evidence(*years: dict) -> list[dict]:
    return [{"label": _fs_label(y), "url": None} for y in years]


def _is_correction(title: str) -> bool:
    """[기재정정], [첨부정정] 같은 정정 공시는 같은 사건을 다시 낸 것이므로 세지 않습니다."""
    return title.startswith("[") and "정정" in title.split("]")[0]


def _matching(filings: list[dict], keywords: tuple[str, ...]) -> list[dict]:
    return [
        f for f in filings
        if not _is_correction(f["title"]) and any(k in f["title"].replace(" ", "") for k in keywords)
    ]


def _filing_evidence(rows: list[dict]) -> list[dict]:
    return [{"label": f"{f['date']} {f['title']}", "url": f.get("url"), "rcept_no": f.get("rcept_no")} for f in rows]


# ---------------------------------------------------------------- 재무 규칙
def rule_capital_impairment(analysis: list[dict]) -> RuleResult:
    r = RuleResult("R1", "재무", "자본잠식",
                   "주의: 자본총계 < 자본금(부분잠식) · 경고: 자본총계 ≤ 0(완전잠식)")
    if not analysis:
        r.status, r.detail = UNKNOWN, "재무제표 없음"
        return r
    last = analysis[-1]
    equity, capital = last["items"].get("total_equity"), last["items"].get("issued_capital")
    r.evidence = _fs_evidence(last)
    if equity is None:
        r.status, r.detail = UNKNOWN, "자본총계를 찾지 못함"
    elif equity <= 0:
        r.status, r.detail = WARN, f"자본총계 {equity / 1e8:,.0f}억 원으로 완전자본잠식"
    elif capital is None:
        r.status, r.detail = UNKNOWN, "자본금을 찾지 못해 부분잠식 여부 판단 불가"
    elif equity < capital:
        rate = (capital - equity) / capital * 100
        r.status = CAUTION
        r.detail = f"자본총계 {equity / 1e8:,.0f}억 원 < 자본금 {capital / 1e8:,.0f}억 원 (잠식률 {rate:.0f}%)"
    else:
        r.detail = f"자본총계 {equity / 1e8:,.0f}억 원 ≥ 자본금 {capital / 1e8:,.0f}억 원"
    return r


def rule_interest_coverage(analysis: list[dict]) -> RuleResult:
    r = RuleResult("R2", "재무", "이자보상배율 1 미만",
                   "주의: 최근 1년 1배 미만 · 경고: 3년 연속 1배 미만(한계기업)")
    values = [(a["year"], a["ratios"].get("interest_coverage")) for a in analysis]
    known = [(y, v) for y, v in values if v is not None]
    if not known:
        if analysis and analysis[-1]["items"].get("interest_expense") == 0:
            r.evidence = _fs_evidence(analysis[-1])
            r.detail = f"{analysis[-1]['year']}년 이자비용 없음(차입금 없음) — 이자 부담 없음"
            return r
        r.status, r.detail = UNKNOWN, "이자보상배율을 계산할 수 없음(이자비용 또는 영업이익 없음)"
        return r
    r.evidence = _fs_evidence(*analysis)
    text = ", ".join(f"{y}년 {v:.1f}배" for y, v in known)
    latest = values[-1][1]
    if len(values) >= 3 and all(v is not None and v < 1 for _, v in values[-3:]):
        r.status, r.detail = WARN, f"3년 연속 1배 미만 — 한계기업 신호 ({text})"
    elif latest is not None and latest < 1:
        r.status, r.detail = CAUTION, f"최근 1년 1배 미만 ({text})"
    else:
        r.detail = text
    return r


def rule_debt_ratio(analysis: list[dict]) -> RuleResult:
    r = RuleResult("R3", "재무", "부채비율", "주의: 200% 초과 · 경고: 400% 초과")
    if not analysis:
        r.status, r.detail = UNKNOWN, "재무제표 없음"
        return r
    last = analysis[-1]
    value = last["ratios"].get("debt_ratio")
    r.evidence = _fs_evidence(last)
    if value is None:
        r.status, r.detail = UNKNOWN, "부채비율 계산 불가(자본잠식이면 R1에서 판정)"
    elif value > 400:
        r.status, r.detail = WARN, f"{last['year']}년 {value:,.1f}%"
    elif value > 200:
        r.status, r.detail = CAUTION, f"{last['year']}년 {value:,.1f}%"
    else:
        r.detail = f"{last['year']}년 {value:,.1f}%"
    return r


def rule_operating_cash_flow(analysis: list[dict]) -> RuleResult:
    r = RuleResult("R4", "재무", "영업활동현금흐름 음수", "주의: 최근 1년 음수 · 경고: 2년 연속 음수")
    values = [(a["year"], a["ratios"].get("operating_cash_flow")) for a in analysis]
    if not values or values[-1][1] is None:
        r.status, r.detail = UNKNOWN, "영업활동현금흐름을 찾지 못함"
        return r
    r.evidence = _fs_evidence(*analysis[-2:])
    text = ", ".join(f"{y}년 {v:,.0f}억 원" for y, v in values[-2:] if v is not None)
    if len(values) >= 2 and values[-2][1] is not None and values[-1][1] < 0 and values[-2][1] < 0:
        r.status, r.detail = WARN, f"2년 연속 음수 ({text})"
    elif values[-1][1] < 0:
        r.status, r.detail = CAUTION, f"최근 1년 음수 ({text})"
    else:
        r.detail = text
    return r


def rule_revenue_drop(analysis: list[dict]) -> RuleResult:
    r = RuleResult("R5", "재무", "매출 급감", "주의: 전년 대비 30% 이상 감소 · 경고: 2년 연속 30% 이상 감소")
    values = [(a["year"], a["ratios"].get("revenue_growth")) for a in analysis]
    if not values or values[-1][1] is None:
        r.status, r.detail = UNKNOWN, "매출액 증가율을 계산할 수 없음"
        return r
    r.evidence = _fs_evidence(*analysis[-2:])
    text = ", ".join(f"{y}년 {v:+.1f}%" for y, v in values[-2:] if v is not None)
    if len(values) >= 2 and values[-2][1] is not None and values[-1][1] <= -30 and values[-2][1] <= -30:
        r.status, r.detail = WARN, f"2년 연속 30% 이상 감소 ({text})"
    elif values[-1][1] <= -30:
        r.status, r.detail = CAUTION, f"전년 대비 30% 이상 감소 ({text})"
    else:
        r.detail = text
    return r


# ---------------------------------------------------------------- 공시 규칙
def _normalize_auditor(name: str) -> str:
    return name.replace("회계법인", "").replace("(주)", "").replace(" ", "").strip()


def rule_audit_opinion(audit_rows: list[dict] | None, reason_if_none: str = "사업보고서 감사의견 정보 없음") -> RuleResult:
    """감사의견이 적정이 아니거나 계속기업 불확실성이 적혀 있으면 경고, 감사인이 바뀌었으면 주의."""
    r = RuleResult("R6", "공시", "감사의견·계속기업·감사인 교체",
                   "주의: 감사인 교체 · 경고: 한정·부적정·의견거절 또는 계속기업 불확실성 언급")
    if not audit_rows:
        r.status, r.detail = UNKNOWN, reason_if_none
        return r

    # 당기 행을 찾습니다(없으면 첫 행). 항목 이름이 바뀌어도 동작하도록 값 전체에서 찾습니다.
    r.evidence = [{"label": "사업보고서 '회계감사인의 명칭 및 감사의견'(DART)", "url": None}]
    current = next((row for row in audit_rows if "당기" in str(row.get("bsns_year", ""))), audit_rows[0])
    texts = " ".join(str(v) for v in current.values() if v)
    opinion = str(current.get("adt_opinion", "")).strip()

    problems = []
    for word in ("의견거절", "부적정", "한정"):
        if word in opinion.replace(" ", "") or (not opinion and word in texts.replace(" ", "")):
            problems.append(f"감사의견 '{word}'")
            break
    if "계속기업" in texts:
        problems.append("감사보고서에 계속기업 관련 불확실성 언급")

    auditors, seen = [], set()  # 화면에는 원래 이름을, 비교에는 정리한 이름을 씁니다
    for row in audit_rows:
        raw = str(row.get("adtor", "")).strip()
        key = _normalize_auditor(raw)
        if key and key != "-" and key not in seen:
            seen.add(key)
            auditors.append(raw)
    changed = len(auditors) > 1

    if problems:
        r.status = WARN
        r.detail = ", ".join(problems) + (f" / 감사인 교체 ({' → '.join(reversed(auditors))})" if changed else "")
    elif changed:
        r.status, r.detail = CAUTION, f"감사인 교체 ({' → '.join(reversed(auditors))}) — 법에 따른 정기 교체일 수도 있음"
    else:
        r.detail = f"감사의견 {opinion or '적정'}" + (f", 감사인 {auditors[0]}" if auditors else "")
    return r


def rule_largest_shareholder_change(filings: list[dict]) -> RuleResult:
    r = RuleResult("R7", "공시", "최대주주 변경", "주의: 최근 12개월 1회 · 경고: 2회 이상")
    hits = _matching(filings, ("최대주주변경",))
    r.evidence = _filing_evidence(hits)
    if len(hits) >= 2:
        r.status = WARN
    elif len(hits) == 1:
        r.status = CAUTION
    r.detail = f"최근 12개월 {len(hits)}회"
    return r


FUNDING_KEYWORDS = ("유상증자결정", "전환사채권발행결정", "신주인수권부사채권발행결정", "교환사채권발행결정")


def rule_frequent_funding(filings: list[dict]) -> RuleResult:
    r = RuleResult("R8", "공시", "잦은 자금조달",
                   "주의: 유상증자·전환사채 등 결정 최근 12개월 3회 이상 · 경고: 5회 이상")
    hits = _matching(filings, FUNDING_KEYWORDS)
    r.evidence = _filing_evidence(hits)
    if len(hits) >= 5:
        r.status = WARN
    elif len(hits) >= 3:
        r.status = CAUTION
    r.detail = f"최근 12개월 {len(hits)}회"
    return r


def rule_distress_events(filings: list[dict]) -> RuleResult:
    r = RuleResult("R9", "공시", "부실 이벤트",
                   "주의: 소송 제기 · 경고: 영업정지, 종속회사의 부도·회생 · "
                   "경고+즉시 '위험' 등급: 회사 자신의 부도 발생, 회생절차 개시신청")
    # 2026-12-14 백테스트 결과로 조정: 종속회사의 부도·회생과 영업정지(행정처분 등 일부 정지 포함)는
    # 회사 자신이 무너진 것과 다르므로 '즉시 위험'이 아니라 일반 경고(3점)로 봅니다.
    severe = _matching(filings, ("부도발생", "영업정지", "회생절차개시"))
    own = [f for f in severe if "종속회사" not in f["title"] and "영업정지" not in f["title"].replace(" ", "")]
    others = [f for f in severe if f not in own]
    lawsuits = _matching(filings, ("소송등의제기",))
    r.evidence = _filing_evidence(severe + lawsuits)
    if own:
        r.status, r.immediate_danger = WARN, True
        r.detail = ", ".join(f["title"] for f in own + others)
    elif others:
        r.status = WARN
        r.detail = ", ".join(f["title"] for f in others) + " (종속회사 또는 영업정지 — 즉시 위험은 아님)"
    elif lawsuits:
        r.status, r.detail = CAUTION, f"소송 제기 공시 {len(lawsuits)}건"
    else:
        r.detail = "최근 12개월 해당 공시 없음"
    return r


def expected_periodic_reports(today: date, corp_cls: str) -> list[tuple[str, str, date]]:
    """12월 결산 법인이 최근 약 11개월 안에 기한이 지난 정기보고서 목록: (보고서 종류, 기간 표기, 제출 기한)."""
    items = []
    for year in (today.year - 1, today.year):
        items.append(("사업보고서", f"({year - 1}.12)", date(year, 3, 31)))   # 결산 후 90일
        if corp_cls in ("Y", "K"):  # 코넥스(N)는 분·반기보고서 제출 의무가 없어 제외
            items.append(("분기보고서", f"({year}.03)", date(year, 5, 15)))   # 분기 후 45일
            items.append(("반기보고서", f"({year}.06)", date(year, 8, 14)))
            items.append(("분기보고서", f"({year}.09)", date(year, 11, 14)))
    window_start = today - timedelta(days=330)
    return [(kind, period, due) for kind, period, due in items if window_start <= due < today]


def rule_late_periodic_reports(filings: list[dict], info: dict, today: date) -> RuleResult:
    r = RuleResult("R10", "공시", "정기보고서 지연", "주의: 제출 기한 지나도 미제출 1건 · 경고: 2건 이상")
    corp_cls, acc_mt = info.get("corp_cls", ""), str(info.get("acc_mt", "")).lstrip("0")
    if corp_cls not in ("Y", "K", "N"):
        r.status, r.detail = UNKNOWN, "상장사만 점검(비상장사는 정기보고서 의무가 다름)"
        return r
    if acc_mt != "12":
        r.status, r.detail = UNKNOWN, "12월 결산 법인만 점검"
        return r
    titles = [f["title"].replace(" ", "") for f in filings]
    missing = [
        f"{kind} {period}" for kind, period, _due in expected_periodic_reports(today, corp_cls)
        if not any(kind in t and period in t for t in titles)
    ]
    if len(missing) >= 2:
        r.status = WARN
    elif len(missing) == 1:
        r.status = CAUTION
    r.detail = "미제출: " + ", ".join(missing) if missing else "기한 내 제출 확인"
    return r


# ---------------------------------------------------------------- 사업자 규칙
def rule_business_status(status: dict | None, reason_if_none: str = "국세청 API 키 없음") -> RuleResult:
    r = RuleResult("R11", "사업자", "휴업·폐업", "경고: 국세청 기준 휴업 또는 폐업(즉시 '위험' 등급)")
    if status is None:
        r.status, r.detail = UNKNOWN, reason_if_none
        return r
    r.evidence = [{"label": "국세청 사업자등록 상태조회", "url": None}]
    if status.get("code") in ("02", "03"):
        r.status, r.immediate_danger = WARN, True
        r.detail = status["label"] + (f" (폐업일 {status['end_date']})" if status.get("end_date") else "")
    else:
        r.detail = status.get("label", "계속사업자")
    return r


def evaluate_rules(analysis, filings, audit_rows, info, business_status, today: date,
                   business_reason: str = "국세청 API 키 없음",
                   audit_reason: str = "사업보고서 감사의견 정보 없음") -> list[RuleResult]:
    return [
        rule_capital_impairment(analysis),
        rule_interest_coverage(analysis),
        rule_debt_ratio(analysis),
        rule_operating_cash_flow(analysis),
        rule_revenue_drop(analysis),
        rule_audit_opinion(audit_rows, audit_reason),
        rule_largest_shareholder_change(filings),
        rule_frequent_funding(filings),
        rule_distress_events(filings),
        rule_late_periodic_reports(filings, info, today),
        rule_business_status(business_status, business_reason),
    ]


# ---------------------------------------------------------------- 위험 등급 (F10)
GRADES = [  # (최소 점수, 등급, 단계)
    (7, "위험", 4),
    (4, "주의", 3),
    (2, "관심", 2),
    (0, "정상", 1),
]


def altman_z_double_prime(items: dict) -> float | None:
    """Altman Z''-Score = 6.56·X1 + 3.26·X2 + 6.72·X3 + 1.05·X4 (비제조·신흥시장용 모형).

    X1 운전자본/총자산, X2 이익잉여금/총자산, X3 영업이익/총자산, X4 자기자본/총부채
    구간: 1.1 미만 위험 구간, 1.1~2.6 회색 구간, 2.6 초과 안전 구간
    """
    need = ("current_assets", "current_liabilities", "retained_earnings", "operating_income",
            "total_assets", "total_equity", "total_liabilities")
    if any(items.get(k) is None for k in need) or not items["total_assets"] or not items["total_liabilities"]:
        return None
    ta = items["total_assets"]
    x1 = (items["current_assets"] - items["current_liabilities"]) / ta
    x2 = items["retained_earnings"] / ta
    x3 = items["operating_income"] / ta
    x4 = items["total_equity"] / items["total_liabilities"]
    return 6.56 * x1 + 3.26 * x2 + 6.72 * x3 + 1.05 * x4


def z_zone(z: float | None) -> tuple[str, int]:
    if z is None:
        return "계산 불가", 0
    if z < 1.1:
        return "위험 구간", 3
    if z <= 2.6:
        return "회색 구간", 1
    return "안전 구간", 0


def risk_grade(rules: list[RuleResult], analysis: list[dict]) -> dict:
    """규칙 점수 + 재무 점수 모형(Altman Z'')을 더해 4단계 등급을 매깁니다.

    2026-12-14 백테스트 결과로 조정: 예전에는 한계기업(이자보상배율 3년 연속 1 미만)에 3점을 한 번 더 줬지만,
    R2 경고(3점)와 같은 신호를 두 번 세는 것이라 없앴습니다('위험' 오경보율 29.6% → 22.3%, 적중률 그대로).
    """
    contributions = []  # (점수, 설명)
    for r in rules:
        if r.points:
            contributions.append((r.points, f"[{r.category}] {r.title}: {r.detail}"))

    z = altman_z_double_prime(analysis[-1]["items"]) if analysis else None
    zone, z_points = z_zone(z)
    if z_points:
        contributions.append((z_points, f"[재무] Altman Z''-Score {z:.2f} ({zone})"))

    score = sum(p for p, _ in contributions)
    immediate = [r for r in rules if r.immediate_danger]
    if immediate:
        label, level = "위험", 4
    else:
        label, level = next((g, lv) for minimum, g, lv in GRADES if score >= minimum)

    reasons = [text for _, text in sorted(contributions, key=lambda c: -c[0])][:3]
    if immediate:
        reasons = [f"[즉시 위험] {r.title}: {r.detail}" for r in immediate] + reasons
        reasons = reasons[:3]

    checked = sum(1 for r in rules if r.status != UNKNOWN)
    return {
        "label": label,
        "level": level,
        "score": score,
        "reasons": reasons,
        "z_score": z,
        "z_zone": zone,
        "immediate": bool(immediate),
        "checked": checked,
        "total_rules": len(rules),
    }
