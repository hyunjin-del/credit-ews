"""관심 기관: 저축은행·신협·농협·새마을금고도 기업처럼 별(★)로 담고, 매일 점검에서 바뀐 것을 경보 피드에 올립니다.

관심기업 표(watchlist)와 점검 기록(monitor_*)을 그대로 같이 씁니다. 기관은 corp_code 칸에
'업권:코드' 모양의 열쇠를 넣어 DART 회사(8자리 숫자)와 섞이지 않게 합니다.
- sb:<예금보험공사 코드>   저축은행
- cu:<금융감독원 금융회사 코드>  신협
- agri:<금융감독원 금융회사 코드> 농협
- mg:<금고 이름>          새마을금고(공시를 붙여 넣은 금고)

기관 자료는 분기·반기마다 바뀌므로, 매일 점검해도 새 자료가 나온 날에만 등급·경보가 바뀌어 알림이 올라갑니다.
"""
import re
from datetime import date

from .early_warning import CAUTION, WARN

SECTORS = {"sb": "저축은행", "cu": "신협", "agri": "농협", "mg": "새마을금고"}
KEY_RE = re.compile(r"^(sb|cu|agri):[0-9A-Za-z]{1,20}$|^mg:[^\s/][^/]{0,59}$")
RULES_VERSION = "inst-2026-12-15"


class InstError(Exception):
    pass


def is_inst_key(key: str) -> bool:
    return bool(KEY_RE.match(key or ""))


def make_key(sector: str, code: str) -> str:
    return f"{sector}:{code}"


def split_key(key: str) -> tuple[str, str]:
    sector, code = key.split(":", 1)
    return sector, code


def evaluate(app, key: str, today: date | None = None) -> dict:
    """기관 하나의 지금 상태: 이름, 업권, 기준월, 규칙, 등급, 화면 주소. 없으면 InstError."""
    from .coop import CoopError
    from .savings import KdicError, bank_overview
    today = today or date.today()
    sector, code = split_key(key)
    try:
        if sector == "sb":
            svc = app.extensions["service"].savings
            if svc is None or svc.client is None:
                raise InstError("공공데이터포털 키(DATA_GO_KR_KEY)가 없어 저축은행 자료를 가져오지 못했습니다.")
            recent = svc.recent(today)
            if not recent:
                raise InstError("예금보험공사 자료가 비어 있습니다.")
            ov = bank_overview(recent)
            org = next((b for b in ov["banks"] if b["code"] == code), None)
            if org is None:
                raise InstError("예금보험공사 자료에서 이 저축은행을 찾지 못했습니다(합병·폐업 가능).")
            return _result(key, org["name"], ov["ym"], org["rules"], org["grade"],
                           ("savings.bank_detail", {"fin_cd": code}))
        if sector in ("cu", "agri"):
            svc = app.extensions.get("coop_service")
            if svc is None or svc.client is None:
                raise InstError("공공데이터포털 키(DATA_GO_KR_KEY)가 없어 상호금융 자료를 가져오지 못했습니다.")
            ov = svc.overview(sector, today)
            org = next((o for o in ov["orgs"] if o["code"] == code), None)
            if org is None:
                raise InstError(f"금융위원회 자료에서 이 {SECTORS[sector]}을(를) 찾지 못했습니다(합병·해산 가능).")
            return _result(key, org["name"], ov["ym"], org["rules"], org["grade"],
                           ("fi.coop_detail", {"kind": sector, "code": code}))
        if sector == "mg":
            from .mg import evaluate as mg_evaluate
            rec = next((r for r in app.extensions["mg_store"].latest_all() if r["data"]["name"] == code), None)
            if rec is None:
                raise InstError("이 새마을금고의 붙여 넣은 공시가 없습니다.")
            ev = mg_evaluate(rec["data"])
            return _result(key, rec["data"]["name"], rec["data"]["base_ym"], ev["rules"], ev["grade"],
                           ("mg.mg_detail", {"rid": rec["id"]}))
    except (KdicError, CoopError) as exc:
        raise InstError(str(exc)) from exc
    raise InstError("알 수 없는 기관입니다.")


def _result(key, name, ym, rules, grade, endpoint):
    sector, _ = split_key(key)
    return {"key": key, "sector": sector, "sector_label": SECTORS[sector], "name": name, "ym": ym,
            "rules": rules, "grade": grade, "endpoint": endpoint,
            "alerts": [r for r in rules if r.status in (WARN, CAUTION)]}


def snapshot(ev: dict) -> dict:
    """비교용 상태(monitor.snapshot과 같은 모양). 기관은 근거 공시 번호가 없어 evidence는 비워 둡니다."""
    rules = {r.rule_id: {"status": r.status, "title": r.title, "category": r.category, "detail": r.detail, "evidence": []}
             for r in ev["rules"]}
    return {"grade": {"label": ev["grade"]["label"], "level": ev["grade"]["level"]}, "rules": rules, "filings": [],
            "rules_version": RULES_VERSION, "ym": ev["ym"]}


def overview_like(ev: dict) -> dict:
    """monitor.diff가 읽는 모양(rules 목록, grade.reasons)."""
    return {"rules": ev["rules"], "grade": ev["grade"]}


def link_for(key: str) -> tuple[str, dict] | None:
    """관심 목록·경보 피드에서 기관 화면으로 가는 주소(자료를 부르지 않고 열쇠만으로)."""
    if not is_inst_key(key):
        return None
    sector, code = split_key(key)
    if sector == "sb":
        return "savings.bank_detail", {"fin_cd": code}
    if sector in ("cu", "agri"):
        return "fi.coop_detail", {"kind": sector, "code": code}
    return "mg.mg_list", {"q": code}
