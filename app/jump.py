"""조기경보 항목의 '→' 화살표가 데려갈 자리(같은 화면 안의 앵커)를 정합니다.

경보마다 구체적인 숫자·내용이 있는 곳으로 보냅니다.
- 재무 규칙(R1~R5): 재무비율 표·주요 재무 항목 표의 그 줄
- 공시 규칙(R7~R9 등): 최근 12개월 공시 목록에서 근거가 된 공시 줄
- 저축은행 지표(S1~S5): 저축은행 건전성 지표 표의 그 줄
- 그 밖(또는 위 자리가 화면에 없을 때): '조기경보 점검 결과' 표의 그 규칙 줄
"""
from __future__ import annotations

# 규칙 → (표 종류, 줄 열쇠, 화살표 설명)
_FIN_ROWS = {
    "R1": ("item", "total_equity", "주요 재무 항목에서 자본총계 보기"),
    "R2": ("ratio", "interest_coverage", "재무비율에서 이자보상배율 보기"),
    "R3": ("ratio", "debt_ratio", "재무비율에서 부채비율 보기"),
    "R4": ("ratio", "operating_cash_flow", "재무비율에서 영업활동현금흐름 보기"),
    "R5": ("ratio", "revenue_growth", "재무비율에서 매출액 증가율 보기"),
}
_SAVINGS_ROWS = {
    "S1": ("bisTotCptRto", "건전성 지표에서 BIS 비율 보기"),
    "S2": ("nplRto", "건전성 지표에서 고정이하여신비율 보기"),
    "S3": ("ovduRt", "건전성 지표에서 연체율 보기"),
    "S4": ("roa", "건전성 지표에서 ROA 보기"),
    "S5": ("lqdtRto", "건전성 지표에서 유동성비율 보기"),
}


def rule_anchor(rule_id: str) -> str:
    return f"rule-{rule_id}"


def ratio_anchor(key: str) -> str:
    return f"ratio-{key}"


def item_anchor(key: str) -> str:
    return f"item-{key}"


def savings_anchor(key: str) -> str:
    return f"sbrow-{key}"


def filing_anchor(rcept_no: str) -> str:
    return f"filing-{rcept_no}"


def rule_targets(rules, *, has_analysis: bool, savings_keys=(), filing_ids=()) -> dict[str, dict]:
    """규칙 번호 → {"href": "#앵커", "label": 설명}. 모든 규칙에 자리가 하나씩 있습니다."""
    savings_keys, filing_ids = set(savings_keys), set(filing_ids)
    out = {}
    for r in rules:
        rid = r.rule_id
        target = None
        if rid in _FIN_ROWS and has_analysis:
            kind, key, label = _FIN_ROWS[rid]
            target = (ratio_anchor(key) if kind == "ratio" else item_anchor(key), label)
        elif rid in _SAVINGS_ROWS and _SAVINGS_ROWS[rid][0] in savings_keys:
            key, label = _SAVINGS_ROWS[rid]
            target = (savings_anchor(key), label)
        else:
            # 근거 공시가 공시 목록에 있으면 그 줄로(가장 최근 근거부터)
            hit = next((e["rcept_no"] for e in r.evidence if e.get("rcept_no") in filing_ids), None)
            if hit:
                target = (filing_anchor(hit), "공시 목록에서 근거 공시 보기")
        if target is None:
            target = (rule_anchor(rid), "점검 결과 표에서 기준과 함께 보기")
        out[rid] = {"href": "#" + target[0], "label": target[1], "rule": rid}
    return out
