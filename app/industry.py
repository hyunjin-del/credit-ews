"""동종업계 비교(F9)입니다. AI 없이 코드로 계산하므로 비용이 들지 않습니다.

질문: "이 회사 등급이 나쁜 게 회사 탓인가, 업종 전체가 어려운 탓인가?"

1) 업종 지도: 상장사마다 DART 기업개황의 업종코드(KSIC)를 한 번 모아 둡니다(관리자가 '업종 정보 수집' 실행).
2) 비교 그룹: 업종코드 앞 3자리가 같은 상장사(5곳 미만이면 앞 2자리 = 중분류).
3) DART '다중회사 주요계정'으로 그룹 회사들의 최근 사업연도 재무를 100곳씩 한 번에 받아 비율을 계산합니다.
4) 업종 중앙값·사분위·적자 기업 비율로 업황을 판정하고, 회사가 업종 안에서 어디쯤인지 비교합니다.
"""
import logging
import math
import statistics
import time

from . import demo_data
from .dart_client import DartError, NoDataError
from .ksic import division_name, group_label

log = logging.getLogger(__name__)

MIN_PEERS = 5
MAX_PEERS = 300
MIN_MAPPED = 50                  # 업종 지도가 이만큼은 모여야 비교를 시작
PEER_TTL = 30 * 24 * 3600        # 업종 재무 통계: 30일
JOB_KEY = "job:industry_map"
JOB_STALE = 10 * 60              # 10분 동안 진행이 없으면 멈춘 작업으로 봄
MAP_SLEEP = 0.12                 # DART에 너무 빠르게 요청하지 않도록 쉬는 시간(초)

# (키, 이름, 단위, 높을수록 나쁜가)
METRICS = [
    ("debt_ratio", "부채비율", "%", True),
    ("current_ratio", "유동비율", "%", False),
    ("operating_margin", "영업이익률", "%", False),
    ("revenue_growth", "매출액 증가율", "%", False),
]


# ---------------------------------------------------------------- 다중회사 주요계정 읽기
_ACCOUNTS = {
    "assets": ["자산총계"], "liabilities": ["부채총계"], "equity": ["자본총계"],
    "current_assets": ["유동자산"], "current_liabilities": ["유동부채"], "capital": ["자본금"],
    "revenue": ["매출액", "수익(매출액)", "영업수익"], "operating_income": ["영업이익", "영업이익(손실)"],
    "net_income": ["당기순이익", "당기순이익(손실)"],
}


def _amount(text) -> float | None:
    text = str(text or "").replace(",", "").strip()
    if text in ("", "-"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_multi_accounts(rows: list[dict], stock_to_corp: dict[str, str]) -> dict[str, dict]:
    """회사별 {계정: 당기 금액, revenue_prev: 전기 매출}. 연결(CFS)이 있으면 연결, 없으면 별도(OFS)."""
    by_company: dict[str, dict[str, dict]] = {}
    for row in rows:
        corp = row.get("corp_code") or stock_to_corp.get((row.get("stock_code") or "").strip())
        if not corp:
            continue
        fs = by_company.setdefault(corp, {}).setdefault(row.get("fs_div") or "OFS", {})
        name = (row.get("account_nm") or "").strip()
        for key, names in _ACCOUNTS.items():
            if name in names and key not in fs:
                fs[key] = _amount(row.get("thstrm_amount"))
                if key == "revenue":
                    fs["revenue_prev"] = _amount(row.get("frmtrm_amount"))
    result = {}
    for corp, sets in by_company.items():
        chosen = sets.get("CFS") if sets.get("CFS", {}).get("assets") else sets.get("OFS")
        if chosen and chosen.get("assets"):
            result[corp] = chosen
    return result


def _ratio(a, b, scale=100.0):
    return None if a is None or not b else a / b * scale


def metrics_from_accounts(acc: dict) -> dict:
    revenue, prev = acc.get("revenue"), acc.get("revenue_prev")
    equity, op = acc.get("equity"), acc.get("operating_income")
    return {
        "debt_ratio": _ratio(acc.get("liabilities"), equity) if equity and equity > 0 else None,
        "current_ratio": _ratio(acc.get("current_assets"), acc.get("current_liabilities")),
        "operating_margin": _ratio(op, revenue) if revenue and revenue > 0 else None,
        "revenue_growth": (revenue / prev - 1) * 100 if revenue is not None and prev and prev > 0 else None,
        "op_loss": op is not None and op < 0,
        "net_loss": acc.get("net_income") is not None and acc["net_income"] < 0,
        "impaired": equity is not None and acc.get("capital") is not None and equity < acc["capital"],
    }


def metrics_from_analysis(year_data: dict) -> dict:
    """우리 재무 분석 결과(같은 정의)에서 회사 지표를 꺼냅니다."""
    ratios, items = year_data["ratios"], year_data["items"]
    equity, capital = items.get("total_equity"), items.get("issued_capital")
    return {
        "debt_ratio": ratios.get("debt_ratio") if equity and equity > 0 else None,
        "current_ratio": ratios.get("current_ratio"),
        "operating_margin": ratios.get("operating_margin"),
        "revenue_growth": ratios.get("revenue_growth"),
        "op_loss": (items.get("operating_income") or 0) < 0,
        "net_loss": (items.get("net_income") or 0) < 0,
        "impaired": equity is not None and capital is not None and equity < capital,
    }


# ---------------------------------------------------------------- 통계와 판정
def _quartiles(values: list[float]) -> tuple[float, float, float]:
    if len(values) < 4:
        mid = statistics.median(values)
        return min(values), mid, max(values)
    q1, q2, q3 = statistics.quantiles(values, n=4, method="inclusive")
    return q1, q2, q3


def _share(peers: list[dict], key: str) -> float:
    return sum(1 for p in peers if p["metrics"].get(key)) * 100 / len(peers)


def industry_condition(stats: dict) -> tuple[str, str]:
    """업황 판정(코드 규칙). (판정, 이유)"""
    med_margin = stats["metrics"]["operating_margin"]["median"]
    med_growth = stats["metrics"]["revenue_growth"]["median"]
    loss_share = stats["shares"]["op_loss"]
    reasons = []
    if med_margin is not None and med_margin < 0:
        reasons.append("영업이익률 중앙값이 0% 미만")
    if loss_share >= 40:
        reasons.append("영업적자 기업이 40% 이상")
    if med_growth is not None and med_growth <= -10:
        reasons.append("매출액 증가율 중앙값이 -10% 이하")
    if reasons:
        return "부진", ", ".join(reasons)
    if med_growth is not None and med_growth < 0:
        reasons.append("매출액 증가율 중앙값이 0% 미만")
    if loss_share >= 25:
        reasons.append("영업적자 기업이 25% 이상")
    if reasons:
        return "둔화", ", ".join(reasons)
    return "보통", "업종 중앙값 기준 뚜렷한 부진 신호 없음"


def company_position(condition: str, weak_count: int, measured: int) -> str:
    """회사 고유 문제인지, 업종 공통 문제인지 판정(코드 규칙)."""
    weak = weak_count >= 2
    if weak and condition == "보통":
        return "업종보다 뚜렷이 나쁨 — 업황보다 회사 고유 요인 가능성이 큼"
    if weak:
        return "업황도 나쁘지만, 회사는 업종 안에서도 하위권"
    if condition in ("부진", "둔화"):
        return "업종 전반과 비슷한 수준 — 업황 영향 가능성이 큼"
    if measured == 0:
        return "비교할 지표가 없음"
    return "업종과 비슷하거나 양호"


def compare(company: dict, peers: list[dict]) -> dict:
    """company: 지표 dict, peers: [{corp_code, corp_name, metrics}]"""
    stats = {"n": len(peers), "metrics": {}, "shares": {
        "op_loss": _share(peers, "op_loss"), "net_loss": _share(peers, "net_loss"),
        "impaired": _share(peers, "impaired"),
        "revenue_decline": sum(1 for p in peers if (p["metrics"].get("revenue_growth") or 0) < 0) * 100 / len(peers),
        "debt_over_400": sum(1 for p in peers if (p["metrics"].get("debt_ratio") or 0) > 400) * 100 / len(peers),
    }}
    weak_count = measured = 0
    for key, label, unit, higher_is_worse in METRICS:
        values = [p["metrics"][key] for p in peers if p["metrics"].get(key) is not None]
        entry = {"label": label, "unit": unit, "higher_is_worse": higher_is_worse, "count": len(values),
                 "company": company.get(key), "q1": None, "median": None, "q3": None, "rank": None, "of": None,
                 "position": "비교 불가"}
        if values:
            entry["q1"], entry["median"], entry["q3"] = _quartiles(values)
        value = company.get(key)
        if value is not None and len(values) >= MIN_PEERS - 1:
            worse = sum(1 for v in values if (v > value if higher_is_worse else v < value))
            rank = worse + 1                      # 나쁜 순서로 몇 번째인지(회사 포함)
            total = len(values) + 1
            entry["rank"], entry["of"] = rank, total
            measured += 1
            if rank <= math.ceil(total / 4):
                entry["position"] = "업종 하위 25%(나쁨)"
                weak_count += 1
            elif rank > total - math.ceil(total / 4):
                entry["position"] = "업종 상위 25%(좋음)"
            else:
                entry["position"] = "업종 중간"
        stats["metrics"][key] = entry
    stats["condition"], stats["condition_reason"] = industry_condition(stats)
    stats["weak_count"], stats["measured"] = weak_count, measured
    stats["position"] = company_position(stats["condition"], weak_count, measured)
    return stats


# ---------------------------------------------------------------- 서비스
class IndustryService:
    def __init__(self, company_service, data_store, demo: bool):
        self.service = company_service
        self.store = data_store
        self.demo = demo
        self.min_mapped = MIN_MAPPED

    # ----- 비교 그룹 -----
    def _candidates(self, corp_code: str, induty: str) -> list[dict]:
        if self.demo:
            return [p for p in demo_data.PEERS if p["induty_code"].startswith(induty) and p["corp_code"] != corp_code]
        return self.store.peers(induty, corp_code)

    def peer_group(self, corp_code: str, induty_code: str) -> tuple[str, list[dict]]:
        code = (induty_code or "").strip()
        for length in (3, 2):
            if len(code) >= length:
                prefix = code[:length]
                peers = self._candidates(corp_code, prefix)
                if len(peers) >= MIN_PEERS or length == 2:
                    return prefix, peers[:MAX_PEERS]
        return code, []

    # ----- 그룹 재무 -----
    def _peer_metrics(self, prefix: str, peers: list[dict], year: int) -> list[dict]:
        if self.demo:
            return [{"corp_code": p["corp_code"], "corp_name": p["corp_name"],
                     "metrics": metrics_from_accounts(p["accounts"])} for p in peers]
        key = f"industry:{prefix}:{year}"
        cached = self.store.get(key, PEER_TTL)
        if cached is not None and cached.get("codes") == sorted(p["corp_code"] for p in peers):
            return cached["peers"]
        stock_to_corp = {(p.get("stock_code") or "").strip(): p["corp_code"] for p in peers}
        names = {p["corp_code"]: p["corp_name"] for p in peers}
        accounts = {}
        codes = [p["corp_code"] for p in peers]
        for start in range(0, len(codes), 100):
            rows = self.service.client.get_multi_accounts(codes[start:start + 100], year)
            accounts.update(parse_multi_accounts(rows, stock_to_corp))
        result = [{"corp_code": c, "corp_name": names.get(c, c), "metrics": metrics_from_accounts(a)}
                  for c, a in accounts.items()]
        self.store.put(key, {"codes": sorted(codes), "peers": result})
        return result

    def comparison(self, corp_code: str, info: dict, analysis: list[dict]) -> dict:
        """화면·보고서용 비교 결과. 비교할 수 없으면 status와 이유만 돌려줍니다."""
        induty = (info.get("induty_code") or "").strip()
        base = {"industry_name": division_name(induty), "induty_code": induty}
        if not induty:
            return {**base, "status": "unavailable", "reason": "DART 기업개황에 업종코드가 없습니다."}
        if not analysis:
            return {**base, "status": "unavailable", "reason": "이 회사의 재무제표가 없어 비교할 수 없습니다."}
        if not self.demo:
            if info.get("stock_code"):
                self.store.save_industry(corp_code, info.get("corp_name", ""), info.get("stock_code"), induty)
            if self.store.industry_count() < self.min_mapped:
                return {**base, "status": "not_ready",
                        "reason": "업종 정보가 아직 수집되지 않았습니다. 관리자가 '데이터 관리'에서 업종 정보 수집을 실행하면 표시됩니다."}
        prefix, peers = self.peer_group(corp_code, induty)
        year = analysis[-1]["year"]
        if len(peers) < MIN_PEERS:
            return {**base, "status": "unavailable", "group": prefix, "group_label": group_label(prefix),
                    "reason": f"같은 업종 상장사가 {len(peers)}곳뿐이라 비교하지 않습니다(최소 {MIN_PEERS}곳)."}
        peer_rows = [p for p in self._peer_metrics(prefix, peers, year) if any(
            p["metrics"].get(k) is not None for k, *_ in METRICS)]
        if len(peer_rows) < MIN_PEERS:
            return {**base, "status": "unavailable", "group": prefix, "group_label": group_label(prefix),
                    "reason": f"{year}년 재무자료가 있는 동종 기업이 {len(peer_rows)}곳뿐입니다."}
        stats = compare(metrics_from_analysis(analysis[-1]), peer_rows)
        return {**base, "status": "ok", "group": prefix, "group_label": group_label(prefix), "year": year,
                "listed_only": True, "demo": self.demo, **stats}

    # ----- 업종 지도 수집 작업 -----
    def map_status(self) -> dict:
        status = self.store.get(JOB_KEY) or {"status": "never"}
        if status.get("status") == "running" and time.time() - status.get("heartbeat", 0) > JOB_STALE:
            status["status"] = "stopped"
        status["mapped"] = self.store.industry_count()
        return status

    def run_map_job(self, sleep=time.sleep):
        """상장사 업종코드를 모읍니다. 이미 모은 회사는 건너뛰므로 중간에 멈춰도 다시 실행하면 이어서 합니다."""
        started = time.time()
        state = {"status": "running", "started": started, "heartbeat": started, "processed": 0, "error": ""}
        self.store.put(JOB_KEY, state)
        try:
            self.service.ensure_corp_codes()
            listed = self.service.db.listed_corps()
            done = self.store.mapped_codes()
            todo = [c for c in listed if c["corp_code"] not in done]
            state.update(total=len(listed), todo=len(todo))
            for i, corp in enumerate(todo, 1):
                try:
                    info = self.service.company(corp["corp_code"])
                except NoDataError:
                    continue
                except DartError as exc:
                    if exc.status in ("020", "010", "011", "012", "901", "network"):
                        raise
                    continue
                if (info.get("induty_code") or "").strip():
                    self.store.save_industry(corp["corp_code"], corp["corp_name"], corp.get("stock_code"),
                                             info["induty_code"].strip())
                state["processed"] = i
                if i % 20 == 0:
                    state["heartbeat"] = time.time()
                    self.store.put(JOB_KEY, state)
                sleep(MAP_SLEEP)
            state.update(status="done", heartbeat=time.time(), finished=time.time())
        except Exception as exc:  # DART 한도 초과 등 — 지금까지 모은 것은 남고, 다시 실행하면 이어서 함
            log.exception("업종 정보 수집 중단")
            state.update(status="failed", heartbeat=time.time(), error=str(exc)[:300])
        self.store.put(JOB_KEY, state)
        return state
