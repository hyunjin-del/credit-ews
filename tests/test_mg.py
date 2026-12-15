"""새마을금고 정기공시 붙여 넣기 진단 테스트. fixtures/mg_jeju_202606.txt는 실제 공시 화면을 복사한 글(2026-12-15)."""
import re
from pathlib import Path

import pytest

from app import create_app
from app import mg
from app.early_warning import CAUTION, OK, WARN
from tests.conftest import NO_LOGIN

JEJU = (Path(__file__).parent / "fixtures" / "mg_jeju_202606.txt").read_text(encoding="utf-8")  # 줄 끝 공백만 정리


def distressed(text=JEJU):
    """가락새마을금고 2026.6 공시 숫자(순자본비율 3.49% 등)로 바꾼 글."""
    rep = {
        "위험가중자산대비자기자본비율\t12.47\t12.12\t0.35": "위험가중자산대비자기자본비율\t2.09\t5.46\t-3.37",
        "순자본비율\t10\t9.89\t0.11": "순자본비율\t3.49\t4.6\t-1.11",
        "손실위험도가중여신비율\t10.62\t9.99\t0.63": "손실위험도가중여신비율\t25.96\t19.09\t6.87",
        "연체대출금비율\t5.93\t4.7\t1.23": "연체대출금비율\t4.07\t2.92\t1.15",
        "총자산순이익률\t0.66\t0.54\t0.12": "총자산순이익률\t-0.65\t-0.63\t-0.02",
        "제주새마을금고\n공시 담당자": "가락새마을금고\n공시 담당자",
    }
    for a, b in rep.items():
        assert a in text, a
        text = text.replace(a, b)
    return text


@pytest.fixture
def app(tmp_path):
    app = create_app({"DEMO_MODE": True, "DATABASE_PATH": str(tmp_path / "d.sqlite3"),
                      "USERS_DB_PATH": str(tmp_path / "users.sqlite3"), "DATABASE_URL": "", **NO_LOGIN})
    app.config["TESTING"] = True
    return app


def post(client, text):
    client.get("/mg")
    with client.session_transaction() as s:
        token = s["csrf"]
    return client.post("/mg", data={"text": text, "csrf_token": token})


# ---------------------------------------------------------------- 읽기
def test_parse_real_disclosure():
    d = mg.parse_disclosure(JEJU)
    assert d["name"] == "제주새마을금고" and d["base_ym"] == "202606" and d["prev_ym"] == "202512"
    assert d["metrics"]["net_capital"] == {"cur": 10.0, "prev": 9.89}
    assert d["metrics"]["overdue"]["cur"] == 5.93 and d["metrics"]["liquidity"]["cur"] == 177.05
    assert d["assets"] == {"cur": 199388.0, "prev": 199925.0}  # 백만원
    assert d["net_income"] == {"cur": 431.0, "prev": 195.0}
    assert d["npl_ratio"] == {"cur": 6.02, "prev": 5.3}
    assert d["rating"] == {"date": "20260630", "grade": 2}
    assert d["accidents"] == [] and d["sanctions"] == []  # 설명 줄('- 제재사항 : …')은 제재로 보지 않음
    assert d["address"].startswith("제주 제주시")


def test_parse_windows_line_endings():
    assert mg.parse_disclosure(JEJU.replace("\n", "\r\n"))["metrics"]["overdue"]["cur"] == 5.93


def test_parse_with_spaces_instead_of_tabs():
    d = mg.parse_disclosure(JEJU.replace("\t", "  "))
    assert d["metrics"]["net_capital"]["cur"] == 10.0 and d["rating"]["grade"] == 2 and d["sanctions"] == []


@pytest.mark.parametrize("text,msg", [
    ("아무 글", "정기공시 글이 아닌"),
    (re.sub(r"\d{4}\s*년", "", JEJU), "기준일"),
    (JEJU.replace("연체대출금비율\t5.93", "연체대출금\t5.93"), "연체대출금비율"),
    ("경영지표 순자본비율 " + "가" * (mg.MAX_TEXT + 1), "너무 깁니다"),
], ids=["not-disclosure", "no-date", "missing-metric", "too-long"])
def test_parse_errors(text, msg):
    with pytest.raises(mg.ParseError, match=msg):
        mg.parse_disclosure(text)


# ---------------------------------------------------------------- 규칙
def test_healthy_jeju_is_normal():
    ev = mg.evaluate(mg.parse_disclosure(JEJU))
    assert ev["grade"]["label"] == "정상" and all(r.status == OK for r in ev["rules"])


def test_distressed_is_danger():
    ev = mg.evaluate(mg.parse_disclosure(distressed()))
    st = {r.rule_id: r for r in ev["rules"]}
    assert st["M1"].status == WARN and st["M1"].immediate_danger
    assert st["M2"].status == WARN and st["M5"].status == CAUTION and st["M3"].status == OK
    assert ev["grade"]["label"] == "위험" and ev["grade"]["immediate"]


def test_thresholds():
    base = mg.parse_disclosure(JEJU)

    def with_(key, value, **extra):
        d = {**base, "metrics": {**base["metrics"], key: {"cur": value, "prev": None}}, **extra}
        return {r.rule_id: r.status for r in mg.mg_rules(d)}
    assert with_("net_capital", 5.0)["M1"] == CAUTION
    assert with_("overdue", 12.5)["M3"] == CAUTION and with_("overdue", 14.5)["M3"] == WARN
    assert with_("loss_weighted", 70)["M4"] == CAUTION and with_("loss_weighted", 95)["M4"] == WARN
    assert with_("roa", -1.2)["M5"] == WARN
    assert with_("liquidity", 95)["M6"] == CAUTION and with_("liquidity", 85)["M6"] == WARN
    small = {"cur": 20_000.0, "prev": None}  # 200억 → 70/80% 기준
    assert with_("liquidity", 75, assets=small)["M6"] == CAUTION and with_("liquidity", 85, assets=small)["M6"] == OK
    assert with_("roa", 0.5, rating={"date": "20260630", "grade": 4})["M7"] == CAUTION
    assert with_("roa", 0.5, accidents=["2026 횡령 500"])["M8"] == CAUTION


# ---------------------------------------------------------------- 화면
def test_paste_saves_and_shows(app):
    client = app.test_client()
    res = post(client, JEJU)
    assert res.status_code == 302 and "/mg/" in res.headers["Location"]
    html = client.get(res.headers["Location"]).get_data(as_text=True)
    assert "제주새마을금고" in html and "순자본비율" in html and "10.00%" in html and "정상" in html
    listing = client.get("/mg").get_data(as_text=True)
    assert "제주새마을금고" in listing and "1,994" in listing  # 총자산 199,388백만원 = 1,994억
    assert "출자금" in listing and "보호 대상이 아닙니다" in listing


def test_same_gumgo_same_date_is_replaced_and_risk_sorted(app):
    client = app.test_client()
    post(client, JEJU)
    post(client, JEJU)
    post(client, distressed())
    items = app.extensions["mg_store"].latest_all()
    assert sorted(i["data"]["name"] for i in items) == ["가락새마을금고", "제주새마을금고"]
    body = client.get("/mg").get_data(as_text=True).split("<tbody>")[1]
    assert body.index("가락새마을금고") < body.index("제주새마을금고")


def test_bad_paste_shows_error(app):
    res = post(app.test_client(), "이건 공시가 아님")
    assert res.status_code == 400 and "정기공시 글이 아닌" in res.get_data(as_text=True)


def test_detail_404_and_delete(app):
    client = app.test_client()
    assert client.get("/mg/zzz").status_code == 404
    assert client.get("/mg/" + "0" * 32).status_code == 404
    loc = post(client, JEJU).headers["Location"]
    rid = loc.rsplit("/", 1)[1]
    with client.session_transaction() as s:
        token = s["csrf"]
    assert client.post(f"/mg/{rid}/delete", data={"csrf_token": token}).status_code == 302
    assert client.get(loc).status_code == 404


def test_paste_requires_csrf(app):
    assert app.test_client().post("/mg", data={"text": JEJU}).status_code in (400, 403)


def test_detail_arrows_go_to_indicator_rows(app):
    import re
    client = app.test_client()
    html = client.get(post(client, JEJU).headers["Location"]).get_data(as_text=True)
    hrefs = re.findall(r'class="jump" href="#([^"]+)"', html)
    # M1~M6은 경영지표 표의 그 줄로, M7 등급·M8 사고·제재는 표에 없어 화살표 없음
    assert hrefs == ["metric-net_capital", "metric-rwa_ratio", "metric-overdue", "metric-loss_weighted",
                     "metric-roa", "metric-liquidity"]
    assert all(f'id="{h}"' in html for h in hrefs)
