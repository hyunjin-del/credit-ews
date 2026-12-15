"""상호금융(신협·농협) 건전성 테스트. 응답 모양은 2026-12-15 실제 API 응답(tableList)을 본떴습니다."""
import json
from datetime import date

import pytest

from app import coop
from app import create_app
from app.early_warning import CAUTION, OK, WARN
from tests.conftest import NO_LOGIN, FakeDartClient


def cu_items(code, name, npl, provision, assets, equity, ni, fixed, ym):
    base = {"basYm": ym, "crno": "1", "fncoCd": code, "fncoNm": name}
    loan = [("A", "총여신", assets * 0.6), ("C", "고정이하여신비율", npl),
            ("D", "대손충당금 적립비율(요적립액 대비)", provision)]
    prof = [("A", "총자산(말잔)", assets), ("B", "자기자본(말잔)", equity), ("C1", "당기순이익", ni),
            ("F", "수지비율", 120 if ni < 0 else 85)]
    return ([{**base, "cdlSdnsItemCd": c, "cdlSdnsItemCdNm": n, "cdlSdnsItemValCtt": str(v)} for c, n, v in loan],
            [{**base, "pfbtItemCd": c, "pfbtItemCdNm": n, "pfbtItemValCtt": str(v)} for c, n, v in prof],
            [{**base, "lqdtItemCd": "A", "lqdtItemCdNm": "고정자산비율", "lqdtItemValCtt": str(fixed)}])


def cu_month(ym, worse=0.0):
    tables = ([], [], [])
    for i in range(30):
        npl, equity, fixed = 3 + i * 0.3, 1e10 * (1 + i % 5), 40 + i * 2
        rows = cu_items(f"00{i:04d}", f"조합{i:02d}", npl, 110, 1e11, equity, 1e8, fixed, ym)
        for t, r in zip(tables, rows):
            t.extend(r)
    rows = cu_items("009999", "정락", 11.89 + worse, 100, 104774381644, 20423712699, -239517550, 76.88, ym)
    for t, r in zip(tables, rows):
        t.extend(r)
    bad = cu_items("008888", "부실", 25, 80, 5e10, -1e9, -3e9, 300, ym)
    for t, r in zip(tables, bad):
        t.extend(r)
    titles = ("신협_주요경영지표_여신건전성", "신협_주요경영지표_수익성", "신협_주요경영지표_유동성")
    return titles, tables


class FakeResponse:
    def __init__(self, payload, status=200):
        self.status_code, self.text = status, json.dumps(payload, ensure_ascii=False)


class FakeSession:
    """실제 API처럼 pageNo·numOfRows로 표마다 잘라서 돌려줌."""
    def __init__(self, months):
        self.months, self.calls = months, []

    def get(self, url, params, timeout):
        self.calls.append((url, params["basYm"], params["pageNo"]))
        ym = params["basYm"]
        if ym not in self.months:
            return FakeResponse({"response": {"header": {"resultCode": "00"}, "body": {"tableList": []}}})
        titles, tables = self.months[ym]
        n, p = params["numOfRows"], params["pageNo"]
        return FakeResponse({"response": {"body": {"tableList": [
            {"title": t, "totalCount": len(rows), "items": {"item": rows[(p - 1) * n:p * n]}}
            for t, rows in zip(titles, tables)]}}})


def client(months=None):
    months = months or {"202606": cu_month("202606", worse=1.5), "202603": cu_month("202603")}
    return coop.CoopClient("secret", session=FakeSession(months))


# ---------------------------------------------------------------- 받아 오기
def test_client_merges_tables_and_pages(monkeypatch):
    monkeypatch.setattr(coop, "PAGE", 10)  # 여러 쪽으로 나눠 받아도 합쳐지는지
    c = client()
    data = c.month("cu", "202606")
    assert len(data) == 32 and data["009999"]["name"] == "정락"
    items = data["009999"]["items"]
    assert items["고정이하여신비율"] == pytest.approx(13.39) and items["총자산(말잔)"] == 104774381644
    assert items["고정자산비율"] == 76.88
    assert max(p for _u, _y, p in c.session.calls) > 1 and "secret" not in str(c.session.calls[0][0])


def test_client_error_messages():
    bad = coop.CoopClient("k", session=FakeSession({}))
    bad.session.get = lambda url, params, timeout: FakeResponse({}, status=401)
    with pytest.raises(coop.CoopError, match="HTTP 401"):
        bad.month("cu", "202606")

    class Xml:
        status_code = 200
        text = "<OpenAPI_ServiceResponse><cmmMsgHeader><returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg></cmmMsgHeader></OpenAPI_ServiceResponse>"
    bad.session.get = lambda url, params, timeout: Xml()
    with pytest.raises(coop.CoopError, match="활용신청"):
        bad.month("cu", "202606")


def test_agri_field_names():
    item = {"basYm": "202606", "cdlSdnsClsfAmt": "5.04", "cdlSdnsDcd": "C", "cdlSdnsDcdNm": "고정이하여신비율",
            "crno": "1", "fncoCd": "0010027100089", "fncoNm": "남서울농협"}
    assert coop._item_fields(item) == ("고정이하여신비율", 5.04)
    assert coop.display_name("남서울농협", "agri") == "남서울농협" and coop.display_name("정락", "cu") == "정락신협"


# ---------------------------------------------------------------- 지표·규칙
def test_metrics_and_rules():
    data = client().month("cu", "202606")
    ms = {code: coop.metrics_of(rec, "202606") for code, rec in data.items()}
    m = ms["009999"]
    assert m["capital"] == pytest.approx(19.49, abs=0.01) and m["assets"] == pytest.approx(1047.74, abs=0.01)
    assert m["roa"] == pytest.approx(-0.457, abs=0.01)  # 6월 누적 → ×2
    ind = coop.industry_stats(list(ms.values()))
    st = {r.rule_id: r for r in coop.coop_rules(m, ind, "202606", "cu")}
    assert st["C4"].status == CAUTION and st["C3"].status == OK and "업권 중앙값" in st["C2"].detail
    bad = {r.rule_id: r for r in coop.coop_rules(ms["008888"], ind, "202606", "cu")}
    assert bad["C1"].status == WARN and bad["C1"].immediate_danger and "자본잠식" in bad["C1"].detail
    assert bad["C3"].status == WARN and bad["C4"].status == WARN and bad["C2"].status == WARN


# ---------------------------------------------------------------- 화면
@pytest.fixture
def app(tmp_path):
    app = create_app({"DEMO_MODE": False, "DART_API_KEY": "test-key", "DART_CLIENT": FakeDartClient(),
                      "DATABASE_PATH": str(tmp_path / "c.sqlite3"), "USERS_DB_PATH": str(tmp_path / "u.sqlite3"),
                      "DATABASE_URL": "", "COOP_CLIENT": client(), **NO_LOGIN})
    app.config["TESTING"] = True
    return app


def test_coop_list_and_detail(app, monkeypatch):
    monkeypatch.setattr(coop, "quarters_before", lambda today, n: ["202609", "202606", "202603", "202512"])
    c = app.test_client()
    html = c.get("/fi/cu").get_data(as_text=True)
    assert "신협 건전성" in html and "전국 신협 32곳" in html and "2026년 6월말" in html
    first = html.split("<tbody>")[1].split("</tr>")[0]
    assert "부실신협" in first and "위험" in first
    assert "▲1.50" in html  # 정락 고정이하여신비율 직전 대비 상승
    detail = c.get("/fi/cu/009999").get_data(as_text=True)
    assert "정락신협" in detail and "자기자본비율(출자금 포함)" in detail and "1억 원" in detail
    assert c.get("/fi/cu/zzz").status_code == 404 and c.get("/fi/xx").status_code == 404
    found = c.get("/fi/cu?q=정락").get_data(as_text=True).split("<tbody>")[1]
    assert "정락신협" in found and "조합01" not in found
    # 두 번째부터는 저장해 둔 자료
    n = len(app.config["COOP_CLIENT"].session.calls)
    c.get("/fi/cu")
    assert len(app.config["COOP_CLIENT"].session.calls) == n


def test_landing_search_and_tabs(app, monkeypatch):
    monkeypatch.setattr(coop, "quarters_before", lambda today, n: ["202606", "202603"])
    c = app.test_client()
    html = c.get("/fi").get_data(as_text=True)
    assert "서민금융기관 건전성" in html and "수협·산림조합" in html and "새마을금고" in html
    res = c.get("/fi?q=정락").get_data(as_text=True)
    assert "정락신협" in res and "신협" in res
    side = c.get("/savings").get_data(as_text=True)
    assert 'class="fi-tab active"' in side and "새마을금고 건전성</span>" not in side  # 메뉴는 하나로


def test_without_key_shows_message(tmp_path):
    app = create_app({"DEMO_MODE": False, "DART_API_KEY": "test-key", "DART_CLIENT": FakeDartClient(),
                      "DATABASE_PATH": str(tmp_path / "c.sqlite3"), "USERS_DB_PATH": str(tmp_path / "u.sqlite3"),
                      "DATABASE_URL": "", **NO_LOGIN})
    html = app.test_client().get("/fi/agri").get_data(as_text=True)
    assert "DATA_GO_KR_KEY" in html


def test_coop_detail_arrows_go_to_metric_rows(app, monkeypatch):
    import re
    monkeypatch.setattr(coop, "quarters_before", lambda today, n: ["202609", "202606", "202603", "202512"])
    html = app.test_client().get("/fi/cu/009999").get_data(as_text=True)
    hrefs = re.findall(r'class="jump" href="#([^"]+)"', html)
    assert hrefs == ["metric-capital", "metric-npl", "metric-provision", "metric-roa", "metric-fixed_asset"]
    assert all(f'id="{h}"' in html for h in hrefs)
