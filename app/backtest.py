"""백테스트: 우리 '위험 등급'이 실제 부실을 얼마나 미리 알아봤는지 과거 자료로 잽니다.

방법(코호트 방식)
1) 기준일: 매년 6월 30일(그해 3월 말까지 나온 사업보고서를 쓸 수 있는 시점).
2) 결과: 기준일 다음 1년 안에 '부실 공시'(부도발생·회생절차개시신청·파산신청·해산사유발생·채권은행 관리절차개시)가 나왔는가.
   - DART 주요사항보고서를 기간별로 전부 훑어 보고서 이름으로 찾습니다.
3) 대상: 1년 안에 부실 공시를 낸 상장사 전부 + 그렇지 않은 상장사 무작위 표본.
   - 기준일 전 1년 안에 이미 부실 공시를 낸 회사는 빼고 셉니다(이미 부실인 회사를 '맞혔다'고 세지 않도록).
4) 각 회사의 위험 등급을 '기준일에 알 수 있던 자료'만으로 다시 계산합니다.
   - 재무제표는 기준일 직전 사업연도까지, 공시는 기준일 전 12개월, 감사의견은 그 사업연도 것.
   - 국세청 사업자 상태(오늘 기준 값)는 미래 정보가 섞이므로 쓰지 않습니다.
5) 등급별 부실률·적중률·오경보율·AUC를 계산해 backtest/result.json 과 companies.csv 로 저장합니다.

실행(Codespace 터미널):  python -m app.backtest          (전체, 약 40~60분)
                         python -m app.backtest --quick  (시험용, 약 10분)
중간에 멈추거나 DART 하루 한도를 넘어도, 다시 실행하면 이미 받은 자료는 저장분을 써서 이어서 합니다.
"""
import argparse
import csv
import json
import random
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from .config import PROJECT_ROOT
from .dart_client import DartError
from .early_warning import RULES_VERSION, evaluate_rules, risk_grade
from .user_store import now_text

OUTCOME_KEYWORDS = ("부도발생", "회생절차개시신청", "파산신청", "해산사유발생", "관리절차개시")
OUTCOME_LABEL = "부도·회생절차 개시신청·파산신청·해산사유 발생·채권은행 관리절차 개시"
LISTED_CLASSES = {"Y", "K", "N"}
SNAPSHOT = (6, 30)
GRADE_ORDER = [("정상", 1), ("관심", 2), ("주의", 3), ("위험", 4)]
RESULT_DIR = PROJECT_ROOT / "backtest"
RESULT_FILE = RESULT_DIR / "result.json"
CSV_FILE = RESULT_DIR / "companies.csv"
RETRY_WAITS = (10, 30, 60)  # 네트워크 오류 때 다시 시도하기 전 쉬는 시간(초)
LONG_TTL = 400 * 24 * 3600  # 과거 자료는 바뀌지 않으므로 오래 저장
NO_BUSINESS = "백테스트에서는 국세청 사업자 상태를 쓰지 않음(현재 값이라 미래 정보가 섞임)"
# 정해진 기간이 끝나면 스스로 해산하는 회사(스팩·선박투자회사). 해산사유발생 공시가 '부실'이 아니라 정상 절차라서 뺍니다.
SPECIAL_PURPOSE_WORDS = ("기업인수목적", "스팩", "선박투자")
# 금융회사(은행·보험·증권 등, 업종코드 64~66)는 일반 기업용 규칙이 맞지 않아 뺍니다(F8 단계에서 따로 다룸).
FINANCIAL_KSIC = ("64", "65", "66")


def is_special_purpose(name: str) -> bool:
    return any(word in (name or "") for word in SPECIAL_PURPOSE_WORDS)


def is_financial(info: dict) -> bool:
    return str(info.get("induty_code") or "").startswith(FINANCIAL_KSIC)


def snapshot_date(year: int) -> date:
    return date(year, *SNAPSHOT)


def shift_year(d: date, years: int) -> date:
    """정확히 n년 앞뒤 날짜(2월 29일은 28일로)."""
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return d.replace(year=d.year + years, day=28)


def is_outcome(report_nm: str) -> bool:
    name = (report_nm or "").replace(" ", "")
    return any(k in name for k in OUTCOME_KEYWORDS)


def windows(start: date, end: date, days: int = 89):
    """DART는 회사를 정하지 않으면 3개월까지만 조회되므로 기간을 잘라 줍니다."""
    cur = start
    while cur <= end:
        stop = min(cur + timedelta(days=days), end)
        yield cur, stop
        cur = stop + timedelta(days=1)


# ---------------------------------------------------------------- DART 호출 속도 조절
class ThrottledClient:
    """DART에 너무 빠르게 요청하지 않도록 호출마다 잠깐 쉽니다(저장분을 쓰면 쉬지 않음)."""

    def __init__(self, client, pause: float, sleep=time.sleep):
        self._client, self._pause, self._sleep = client, pause, sleep
        self.calls = 0

    def __getattr__(self, name):
        attr = getattr(self._client, name)
        if not callable(attr):
            return attr

        def wrapped(*args, **kwargs):
            # 연결이 잠깐 끊기는 일은 흔해서, 네트워크 오류는 쉬었다가 3번까지 다시 시도합니다.
            for wait in (*RETRY_WAITS, None):
                self.calls += 1
                try:
                    return attr(*args, **kwargs)
                except DartError as exc:
                    if exc.status != "network" or wait is None:
                        raise
                    self._sleep(wait)
                finally:
                    if self._pause:
                        self._sleep(self._pause)
        return wrapped


# ---------------------------------------------------------------- 1) 부실 공시 찾기
def scan_events(client, db, start: date, end: date, log=print) -> list[dict]:
    """기간 안의 모든 주요사항보고서(B)에서 부실 공시를 찾습니다. 회사별·날짜별 목록."""
    found = []
    for begin, stop in windows(start, end):
        b, e = begin.strftime("%Y%m%d"), stop.strftime("%Y%m%d")
        page, total = 1, 1
        while page <= total:
            key = f"bt:scan:B:{b}:{e}:{page}"
            data = db.cache_get(key, LONG_TTL)
            if data is None:
                data = client.list_all_filings_page(b, e, "B", page)
                db.cache_set(key, data)
            total = int(data.get("total_page") or 0)
            for row in data.get("list", []):
                if is_outcome(row.get("report_nm", "")):
                    found.append({"corp_code": row.get("corp_code"), "corp_name": (row.get("corp_name") or "").strip(),
                                  "corp_cls": row.get("corp_cls"), "date": row.get("rcept_dt"),
                                  "title": (row.get("report_nm") or "").strip(), "rcept_no": row.get("rcept_no")})
            page += 1
        log(f"  부실 공시 검색 {b}~{e}: 지금까지 {len(found)}건")
    return found


def first_event(events: list[dict], corp_code: str, start: date, end: date) -> dict | None:
    """(start, end] 사이 그 회사의 가장 이른 부실 공시."""
    hits = [ev for ev in events if ev["corp_code"] == corp_code
            and start < datetime.strptime(ev["date"], "%Y%m%d").date() <= end]
    return min(hits, key=lambda ev: ev["date"]) if hits else None


# ---------------------------------------------------------------- 2) 기준일 등급 다시 계산
def grade_at(service, corp_code: str, snapshot: date, corp_cls: str | None = None) -> dict | str | None:
    """기준일에 알 수 있던 자료만으로 등급 계산. 재무제표가 없으면 None, 금융회사면 'financial'."""
    info = dict(service.company(corp_code))
    if is_financial(info):
        return "financial"
    if corp_cls:
        info["corp_cls"] = corp_cls  # 지금은 상장폐지됐어도 기준일 당시 시장으로 판단
    analysis = service.financial_analysis(corp_code, snapshot)
    if not analysis:
        return None
    filings = service.filings(corp_code, snapshot)
    audit_rows, audit_reason = service.audit_opinion(corp_code, analysis[-1]["year"])
    rules = evaluate_rules(analysis, filings, audit_rows, info, None, snapshot, NO_BUSINESS, audit_reason)
    grade = risk_grade(rules, analysis)
    return {"grade": grade["label"], "level": grade["level"], "score": grade["score"], "z": grade.get("z_score"),
            "fs_year": analysis[-1]["year"], "reasons": grade.get("reasons", [])[:3],
            "corp_name": info.get("corp_name", "")}


# ---------------------------------------------------------------- 3) 성적 계산
def auc(event_scores: list[float], control_scores: list[float]) -> float | None:
    """점수가 높을수록 위험하다고 볼 때, 부실 회사가 비교 회사보다 점수가 높을 확률(동점은 절반)."""
    if not event_scores or not control_scores:
        return None
    wins = 0.0
    for e in event_scores:
        for c in control_scores:
            wins += 1.0 if e > c else 0.5 if e == c else 0.0
    return wins / (len(event_scores) * len(control_scores))


def summarize(rows: list[dict], cohorts: list[dict]) -> dict:
    """rows: {group: event/control, cohort, level, score, ...}, cohorts: {date, pool, controls_tried}
    비교 회사는 표본이므로, 등급별 부실률은 '모집단 크기 ÷ 뽑아 본 수' 가중치로 되돌려 계산합니다.
    (뽑았지만 재무제표가 없어 빠진 회사만큼 모집단도 줄어든 것으로 봅니다.)"""
    weight = {c["date"]: (c["pool"] / (c.get("controls_tried") or c["controls_used"])) if c["controls_used"] else 0.0
              for c in cohorts}
    events = [r for r in rows if r["group"] == "event"]
    controls = [r for r in rows if r["group"] == "control"]
    by_grade = []
    for label, level in GRADE_ORDER:
        e = sum(1 for r in events if r["level"] == level)
        c = sum(1 for r in controls if r["level"] == level)
        wc = sum(weight[r["cohort"]] for r in controls if r["level"] == level)
        by_grade.append({"grade": label, "level": level, "events": e, "controls": c,
                         "default_rate": round(e * 100 / (e + wc), 2) if (e + wc) else None})
    total_w = sum(weight[r["cohort"]] for r in controls)
    base = round(len(events) * 100 / (len(events) + total_w), 2) if (events or total_w) else None

    def pct(part, whole):
        return round(part * 100 / whole, 1) if whole else None
    return {
        "events": len(events), "controls": len(controls), "base_rate": base,
        "by_grade": by_grade,
        "hit_rate_caution": pct(sum(1 for r in events if r["level"] >= 3), len(events)),
        "hit_rate_danger": pct(sum(1 for r in events if r["level"] >= 4), len(events)),
        "false_alarm_caution": pct(sum(1 for r in controls if r["level"] >= 3), len(controls)),
        "false_alarm_danger": pct(sum(1 for r in controls if r["level"] >= 4), len(controls)),
        "auc": (round(a, 3) if (a := auc([r["score"] for r in events], [r["score"] for r in controls])) is not None
                else None),
    }


# ---------------------------------------------------------------- 실행
@dataclass
class Options:
    cohorts: list[int]
    controls: int
    seed: int = 42
    pause: float = 0.1


FATAL = ("020", "010", "011", "012", "901", "800", "network")  # 계속해도 소용없는 오류 → 멈춤


def listed_class(ev: dict, db) -> str | None:
    """부실 공시 당시 상장사였는지. DART 목록의 법인구분은 '지금' 값이라 상장폐지 후엔 E로 나올 수 있어,
    종목코드가 남아 있으면 상장사였던 것으로 봅니다(시장 구분은 코스닥으로 추정)."""
    if ev.get("corp_cls") in LISTED_CLASSES:
        return ev["corp_cls"]
    corp = db.get_corp(ev["corp_code"])
    if corp and (corp.get("stock_code") or "").strip():
        return "K"
    return None


def safe_grade(service, corp_code: str, snapshot: date, corp_cls: str | None = None) -> dict | None | str:
    """등급 계산. 재무제표가 없으면 None, 금융회사면 'financial', 회사 자료 오류면 'error',
    한도 초과 같은 치명적 오류는 그대로 올림."""
    try:
        return grade_at(service, corp_code, snapshot, corp_cls)
    except DartError as exc:
        if exc.status in FATAL:
            raise
        return "error"


def run(service, options: Options, today: date | None = None, log=print, sleep=time.sleep) -> dict:
    today = today or date.today()
    for year in options.cohorts:
        if shift_year(snapshot_date(year), 1) >= today:
            raise ValueError(f"{year}년 기준일은 아직 1년이 지나지 않아 결과를 볼 수 없습니다.")
    service.client = ThrottledClient(service.client, options.pause, sleep)
    service.ensure_corp_codes()
    listed = service.db.listed_corps()
    first = shift_year(snapshot_date(min(options.cohorts)), -1)
    last = shift_year(snapshot_date(max(options.cohorts)), 1)
    log(f"1/3 부실 공시 찾기: {first} ~ {last} 주요사항보고서")
    events = scan_events(service.client, service.db, first, last, log)
    rng = random.Random(options.seed)
    rows, cohorts = [], []
    excluded = {"already_distressed": 0, "unlisted": 0, "special_purpose": 0, "financial": 0,
                "no_financials_event": 0, "error_event": 0, "no_financials_control": 0, "error_control": 0}

    log("2/3 기준일 등급 다시 계산")
    for year in options.cohorts:
        s = snapshot_date(year)
        end, before = shift_year(s, 1), shift_year(s, -1)
        busy = set()  # 이 기준일 앞뒤 1년 안에 부실 공시가 있는 회사 → 비교 회사에서 뺌
        cohort_events = []
        for code in sorted({ev["corp_code"] for ev in events}):
            ev = first_event(events, code, s, end)
            prior = first_event(events, code, before, s)
            if ev or prior:
                busy.add(code)
            if not ev:
                continue
            if is_special_purpose(ev["corp_name"]):
                excluded["special_purpose"] += 1
                continue
            if prior:
                excluded["already_distressed"] += 1
                continue
            cls = listed_class(ev, service.db)
            if cls is None:
                excluded["unlisted"] += 1
                continue
            cohort_events.append((ev, cls))
        log(f"  {s}: 1년 안에 부실 공시를 낸 상장사 {len(cohort_events)}곳")
        n_events = 0
        for ev, cls in cohort_events:
            g = safe_grade(service, ev["corp_code"], s, cls)
            if g == "financial":
                excluded["financial"] += 1
                continue
            if g is None or g == "error":
                excluded["no_financials_event" if g is None else "error_event"] += 1
                continue
            n_events += 1
            rows.append({"group": "event", "cohort": s.isoformat(), "corp_code": ev["corp_code"],
                         "corp_name": ev["corp_name"] or g["corp_name"], "event_date": ev["date"],
                         "event_title": ev["title"], "event_rcept_no": ev["rcept_no"], **g})

        pool = [c for c in listed if c["corp_code"] not in busy and not is_special_purpose(c["corp_name"])]
        rng.shuffle(pool)
        used = tried = 0
        for corp in pool:
            if used >= options.controls:
                break
            tried += 1
            g = safe_grade(service, corp["corp_code"], s)
            if g == "financial":  # 뽑아 본 수에는 넣어, 그만큼 모집단도 줄어든 것으로 계산
                excluded["financial"] += 1
                continue
            if g is None or g == "error":
                excluded["no_financials_control" if g is None else "error_control"] += 1
                continue
            used += 1
            rows.append({"group": "control", "cohort": s.isoformat(), "corp_code": corp["corp_code"],
                         "corp_name": corp["corp_name"], "event_date": "", "event_title": "", "event_rcept_no": "",
                         **g})
        cohorts.append({"date": s.isoformat(), "events": n_events, "controls_used": used, "controls_tried": tried,
                        "pool": len(pool)})
        log(f"  {s}: 비교 회사 {used}곳 계산 완료 (DART 호출 누적 {service.client.calls}회)")

    log("3/3 성적 계산")
    summary = summarize(rows, cohorts)
    return {"generated_at": now_text()[:16],
            "params": {"cohorts": [snapshot_date(y).isoformat() for y in options.cohorts],
                       "controls_per_cohort": options.controls, "seed": options.seed, "horizon": "1년",
                       "rules_version": RULES_VERSION,
                       "outcome": OUTCOME_LABEL, "outcome_keywords": list(OUTCOME_KEYWORDS)},
            "cohorts": cohorts, "excluded": excluded, "summary": summary, "rows": rows,
            "dart_calls": service.client.calls}


def save(result: dict, directory: Path = RESULT_DIR) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    json_path, csv_path = directory / RESULT_FILE.name, directory / CSV_FILE.name
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:  # 엑셀에서 한글이 깨지지 않게 BOM 포함
        writer = csv.writer(f)
        writer.writerow(["기준일", "구분", "회사명", "고유번호", "기준일 등급", "점수", "Altman Z''", "사용한 사업연도",
                         "부실 공시일", "부실 공시명", "등급 주요 근거"])
        for r in result["rows"]:
            writer.writerow([r["cohort"], "1년 내 부실" if r["group"] == "event" else "비교(부실 없음)", r["corp_name"],
                             r["corp_code"], r["grade"], r["score"], "" if r.get("z") is None else round(r["z"], 2),
                             r["fs_year"], r["event_date"], r["event_title"], " / ".join(r.get("reasons", []))])
    return json_path, csv_path


# ---------------------------------------------------------------- 화면에서 읽기
_cache = {"mtime": None, "data": None}


def load_result(path: Path = RESULT_FILE) -> dict | None:
    """저장된 백테스트 결과. 파일이 바뀌면 다시 읽습니다."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    if _cache["mtime"] != mtime or _cache.get("path") != str(path):
        try:
            _cache.update(mtime=mtime, path=str(path), data=json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None
    return _cache["data"]


def grade_rate(result: dict | None, label: str) -> dict | None:
    if not result:
        return None
    for g in result["summary"]["by_grade"]:
        if g["grade"] == label:
            return g
    return None


def example_result() -> dict:
    """데모 모드에서 화면 모양을 보여 주기 위한 '예시' 결과(가상 숫자). 실제 검증 결과가 아닙니다."""
    plan = {  # 기준일마다 (등급 단계 → (부실 회사 수, 비교 회사 수))
        1: (2, 53), 2: (2, 16), 3: (4, 8), 4: (7, 3),
    }
    scores = {1: [0, 1], 2: [2, 3], 3: [4, 5, 6], 4: [7, 9, 12]}
    labels = {lv: lb for lb, lv in GRADE_ORDER}
    rows, cohorts = [], []
    for year in (2022, 2023, 2024, 2025):
        s = snapshot_date(year).isoformat()
        for level, (n_event, n_control) in plan.items():
            for group, n in (("event", n_event), ("control", n_control)):
                for i in range(n):
                    rows.append({"group": group, "cohort": s, "level": level, "grade": labels[level],
                                 "score": scores[level][i % len(scores[level])]})
        cohorts.append({"date": s, "events": sum(v[0] for v in plan.values()), "controls_used": 80,
                        "controls_tried": 90, "pool": 2600})
    return {"example": True, "generated_at": "예시", "cohorts": cohorts, "rows": [],
            "excluded": {"already_distressed": 3, "unlisted": 5, "no_financials_event": 4, "error_event": 0,
                         "no_financials_control": 40, "error_control": 0},
            "params": {"cohorts": [c["date"] for c in cohorts], "controls_per_cohort": 80, "seed": 42,
                       "horizon": "1년", "outcome": OUTCOME_LABEL,
                       "outcome_keywords": list(OUTCOME_KEYWORDS)},
            "summary": summarize(rows, cohorts), "dart_calls": 0}


def current(config) -> dict | None:
    """화면에 쓸 결과: 데모 모드면 예시, 아니면 저장된 실제 결과(없으면 None)."""
    if config.get("DEMO_MODE"):
        return example_result()
    return load_result(Path(config.get("BACKTEST_FILE") or RESULT_FILE))


def grade_note(result: dict | None, label: str) -> str | None:
    """'이 등급 회사의 1년 내 부실 발생률' 한 줄. 보고서 근거 블록에 넣습니다(예시 결과는 넣지 않음)."""
    if not result or result.get("example"):
        return None
    g = grade_rate(result, label)
    if not g or g["default_rate"] is None:
        return None
    s = result["summary"]
    period = f"{result['params']['cohorts'][0]}~{result['params']['cohorts'][-1]}"
    return (f"백테스트(기준일 {period}, 부실 {s['events']}곳·비교 {s['controls']}곳): "
            f"'{label}' 등급 회사의 1년 내 부실 공시 발생률 {g['default_rate']}% (전체 평균 {s['base_rate']}%)")


# ---------------------------------------------------------------- 명령줄
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="위험 등급 백테스트")
    parser.add_argument("--cohorts", nargs="+", type=int, default=[2022, 2023, 2024, 2025],
                        help="기준일 연도(그해 6월 30일). 기본 2022 2023 2024 2025")
    parser.add_argument("--controls", type=int, default=80, help="기준일마다 뽑을 비교 회사 수(기본 80)")
    parser.add_argument("--seed", type=int, default=42, help="무작위 표본 번호(같으면 같은 회사가 뽑힘)")
    parser.add_argument("--quick", action="store_true", help="시험용: 2023·2024 기준일, 비교 회사 25곳")
    args = parser.parse_args(argv)
    if args.quick:
        args.cohorts, args.controls = [2023, 2024], 25

    from . import create_app
    app = create_app({"CACHE_TTL_FILINGS": LONG_TTL, "CACHE_TTL_FINANCIALS": LONG_TTL,
                      "CACHE_TTL_COMPANY": LONG_TTL, "CACHE_TTL_AUDIT": LONG_TTL})
    if app.config["DEMO_MODE"]:
        print("DART 키(DART_API_KEY)가 없어 백테스트를 할 수 없습니다. .env 를 확인하세요.")
        return 1
    print(f"백테스트 시작: 기준일 {args.cohorts}, 기준일마다 비교 회사 {args.controls}곳")
    started = time.time()
    try:
        result = run(app.extensions["service"], Options(args.cohorts, args.controls, args.seed),
                     log=lambda m: print(m, flush=True))
    except DartError as exc:
        print(f"\nDART 오류로 멈췄습니다: {exc}")
        print("하루 사용 한도(020)라면 내일 같은 명령을 다시 실행하세요. 이미 받은 자료는 저장돼 있어 이어서 합니다.")
        return 1
    except ValueError as exc:
        print(exc)
        return 1
    json_path, csv_path = save(result)
    s = result["summary"]
    print(f"\n완료 ({(time.time() - started) / 60:.0f}분, DART 호출 {result['dart_calls']}회)")
    print(f"부실 {s['events']}곳 · 비교 {s['controls']}곳 · 적중률(주의 이상) {s['hit_rate_caution']}% · "
          f"오경보율(주의 이상) {s['false_alarm_caution']}% · AUC {s['auc']}")
    for g in s["by_grade"]:
        print(f"  {g['grade']}: 부실 {g['events']} / 비교 {g['controls']} → 1년 내 부실률 {g['default_rate']}%")
    print(f"\n저장: {json_path.relative_to(PROJECT_ROOT)}, {csv_path.relative_to(PROJECT_ROOT)}")
    print("소스 제어에서 이 두 파일을 Commit → Sync Changes 하면 사이트에 결과가 표시됩니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
