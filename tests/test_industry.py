"""동종업계 비교(F9) 테스트입니다."""
import pytest

from app import create_app, industry
from app.dart_client import DartError, NoDataError
from app.data_store import DataStore
from app.ksic import division_name, group_label
from app.user_store import SqliteBackend, UserStore
from tests.conftest import FakeDartClient

CORP = "00126380"  # 가짜 DART의 '테스트전자' (업종코드 264)


def acc_rows(corp, stock, fs, revenue, prev, op, net, assets, liab, equity, ca=None, cl=None, cap=None):
    def row(name, cur, before=None):
        return {"corp_code": corp, "stock_code": stock, "fs_div": fs, "account_nm": name,
                "thstrm_amount": "" if cur is None else f"{cur:,}", "frmtrm_amount": "" if before is None else f"{before:,}"}
    rows = [row("매출액", revenue, prev), row("영업이익", op), row("당기순이익", net), row("자산총계", assets),
            row("부채총계", liab), row("자본총계", equity)]
    if ca is not None:
        rows += [row("유동자산", ca), row("유동부채", cl), row("자본금", cap)]
    return rows


class PeerDart(FakeDartClient):
    """테스트전자(264)와 같은 업종 상장사 6곳 + 다른 업종 1곳."""
    PEERS = {f"0000010{i}": (f"부품{i}", f"10000{i}", "2641" if i < 4 else "2642") for i in range(1, 7)}
    OTHER = {"00000200": ("건설사", "200000", "41221")}

    def download_corp_codes(self):
        rows = super().download_corp_codes()
        for code, (name, stock, _) in {**self.PEERS, **self.OTHER}.items():
            rows.append({"corp_code": code, "corp_name": name, "stock_code": stock, "modify_date": "20260101"})
        return rows

    def get_company(self, corp_code):
        if corp_code in self.PEERS or corp_code in self.OTHER:
            self.calls.append(("company", corp_code))
            name, stock, induty = {**self.PEERS, **self.OTHER}[corp_code]
            return {"corp_code": corp_code, "corp_name": name, "stock_code": stock, "induty_code": induty, "corp_cls": "K"}
        return super().get_company(corp_code)

    def get_multi_accounts(self, corp_codes, year, report="annual"):
        self.calls.append(("multi", tuple(corp_codes), year))
        rows = []
        for i, code in enumerate(corp_codes, 1):
            stock = self.PEERS.get(code, ("", "", ""))[1]
            # 매출 감소·적자 기업이 섞인 업종
            rows += acc_rows(code, stock, "CFS", 1000 - i * 50, 1000, 50 - i * 20, 30 - i * 20, 2000, 900 + i * 100, 1100 - i * 100,
                             900, 700, 300)
        return rows


def make_app(tmp_path, client, **config):
    base = {"DEMO_MODE": False, "DART_API_KEY": "k", "DATABASE_PATH": str(tmp_path / "live.sqlite3"), "DART_CLIENT": client,
            "SITE_USERS": "", "ON_RENDER": False, "USERS_DB_PATH": str(tmp_path / "users.sqlite3"), "AI_SYNC": True}
    base.update(config)
    app = create_app(base)
    app.config["TESTING"] = True
    app.extensions["industry"].min_mapped = 3
    return app


# ---------------------------------------------------------------- 계산
def test_parse_multi_accounts_prefers_consolidated_and_maps_stock_codes():
    rows = (acc_rows("", "111111", "OFS", 90, 80, 9, 5, 200, 100, 100)
            + acc_rows("", "111111", "CFS", 100, 80, 10, 6, 300, 120, 180)
            + acc_rows("C2", "", "OFS", 50, None, -5, -8, 100, 80, 20))
    parsed = industry.parse_multi_accounts(rows, {"111111": "C1"})
    assert parsed["C1"]["assets"] == 300 and parsed["C1"]["revenue_prev"] == 80
    m = industry.metrics_from_accounts(parsed["C1"])
    assert m["debt_ratio"] == pytest.approx(66.67, 0.01) and m["revenue_growth"] == pytest.approx(25.0)
    m2 = industry.metrics_from_accounts(parsed["C2"])
    assert m2["op_loss"] and m2["net_loss"] and m2["revenue_growth"] is None and m2["current_ratio"] is None


def test_metrics_skip_negative_equity_and_flag_impairment():
    m = industry.metrics_from_accounts({"liabilities": 100, "equity": -10, "capital": 50, "revenue": 0,
                                        "operating_income": 1})
    assert m["debt_ratio"] is None and m["impaired"] and m["operating_margin"] is None


def peer(value_sets):
    return [{"corp_code": str(i), "corp_name": str(i), "metrics": m} for i, m in enumerate(value_sets)]


def test_compare_ranks_company_and_judges_condition():
    peers = peer([{"debt_ratio": d, "current_ratio": 120, "operating_margin": 5, "revenue_growth": 3, "op_loss": False}
                  for d in (80, 100, 120, 140, 160, 180, 200)])
    bad = industry.compare({"debt_ratio": 700, "current_ratio": 40, "operating_margin": -10, "revenue_growth": -20}, peers)
    assert bad["condition"] == "보통" and bad["weak_count"] == 4
    assert bad["metrics"]["debt_ratio"]["rank"] == 1 and bad["metrics"]["debt_ratio"]["of"] == 8
    assert bad["metrics"]["debt_ratio"]["median"] == 140
    assert "회사 고유 요인" in bad["position"]
    good = industry.compare({"debt_ratio": 50, "current_ratio": 200, "operating_margin": 9, "revenue_growth": 8}, peers)
    assert good["metrics"]["debt_ratio"]["position"] == "업종 상위 25%(좋음)" and good["weak_count"] == 0


def test_condition_rules():
    def stats(margin, growth, loss):
        return {"metrics": {"operating_margin": {"median": margin}, "revenue_growth": {"median": growth}},
                "shares": {"op_loss": loss}}
    assert industry.industry_condition(stats(-1, 2, 10))[0] == "부진"
    assert industry.industry_condition(stats(3, -12, 10))[0] == "부진"
    assert industry.industry_condition(stats(3, 2, 45))[0] == "부진"
    assert industry.industry_condition(stats(3, -1, 10))[0] == "둔화"
    assert industry.industry_condition(stats(3, 2, 30))[0] == "둔화"
    assert industry.industry_condition(stats(3, 2, 10))[0] == "보통"
    assert "업황 영향" in industry.company_position("부진", 1, 4)
    assert "하위권" in industry.company_position("둔화", 3, 4)


def test_ksic_names():
    assert division_name("264") == "전자부품·컴퓨터·영상·음향 및 통신장비 제조업"
    assert division_name("41221") == "종합 건설업" and division_name("") == "업종 미상"
    assert group_label("264").endswith("(세부 업종코드 264)")


# ---------------------------------------------------------------- 업종 지도와 비교
def test_comparison_waits_for_industry_map(tmp_path):
    app = make_app(tmp_path, PeerDart())
    app.extensions["industry"].min_mapped = 50
    html = app.test_client().get(f"/company/{CORP}").get_data(as_text=True)
    assert "동종업계 비교" in html and "업종 정보가 아직 수집되지 않았습니다" in html and "데이터 관리로 가기" in html


def test_map_job_then_comparison(tmp_path):
    client = PeerDart()
    app = make_app(tmp_path, client)
    service = app.extensions["industry"]
    state = service.run_map_job(sleep=lambda _s: None)
    assert state["status"] == "done"
    assert app.extensions["data_store"].industry_count() == 8  # 상장사 8곳(테스트전자 포함)

    overview = app.extensions["service"].company_overview(CORP)
    result = service.comparison(CORP, overview["info"], overview["analysis"])
    assert result["status"] == "ok" and result["group"] == "264" and result["n"] == 6  # 세부 업종 264에 6곳
    assert result["year"] == overview["analysis"][-1]["year"]
    assert result["condition"] in ("부진", "둔화") and result["shares"]["op_loss"] > 0
    multi_calls = [c for c in client.calls if c[0] == "multi"]
    service.comparison(CORP, overview["info"], overview["analysis"])  # 두 번째는 저장해 둔 업종 통계 사용
    assert len([c for c in client.calls if c[0] == "multi"]) == len(multi_calls) == 1

    html = app.test_client().get(f"/company/{CORP}").get_data(as_text=True)
    assert "업황 " in html and "나쁜 순" in html and "업종 중앙값" in html


def test_map_job_resumes_and_stops_on_dart_limit(tmp_path):
    class LimitedDart(PeerDart):
        def __init__(self):
            super().__init__()
            self.left = 3

        def get_company(self, corp_code):
            if corp_code in self.PEERS or corp_code in self.OTHER:
                self.left -= 1
                if self.left < 0:
                    raise DartError("020")
            return super().get_company(corp_code)

    client = LimitedDart()
    app = make_app(tmp_path, client)
    service = app.extensions["industry"]
    state = service.run_map_job(sleep=lambda _s: None)
    assert state["status"] == "failed" and "요청" in state["error"] or state["error"]
    first = app.extensions["data_store"].industry_count()
    assert 0 < first < 8
    client.left = 100
    assert service.run_map_job(sleep=lambda _s: None)["status"] == "done"
    assert app.extensions["data_store"].industry_count() == 8


def test_map_status_detects_stopped_job(tmp_path):
    store = DataStore(UserStore(SqliteBackend(str(tmp_path / "s.sqlite3"))))
    store.put(industry.JOB_KEY, {"status": "running", "heartbeat": 0})
    service = industry.IndustryService(None, store, demo=False)
    assert service.map_status()["status"] == "stopped" and service.map_status()["mapped"] == 0


def test_few_peers_is_reported(tmp_path):
    class Lonely(PeerDart):
        PEERS = {"00000101": ("부품1", "100001", "2641")}
    app = make_app(tmp_path, Lonely())
    app.extensions["industry"].min_mapped = 1
    app.extensions["industry"].run_map_job(sleep=lambda _s: None)
    overview = app.extensions["service"].company_overview(CORP)
    result = app.extensions["industry"].comparison(CORP, overview["info"], overview["analysis"])
    assert result["status"] == "unavailable" and "1곳뿐" in result["reason"]


def test_data_store_kv_and_ttl(tmp_path):
    now = [100.0]
    store = DataStore(UserStore(SqliteBackend(str(tmp_path / "s.sqlite3"))), clock=lambda: now[0])
    store.put("a", {"x": 1})
    store.put("a", {"x": 2})
    assert store.get("a") == {"x": 2}
    now[0] += 50
    assert store.get("a", max_age=10) is None and store.get("a", max_age=100) == {"x": 2}
    store.save_industry("1", "A", "111", "2641")
    store.save_industry("1", "A2", "111", "2642")
    store.save_industry("2", "B", None, "2641")
    assert store.industry_count() == 2 and store.mapped_codes() == {"1", "2"}
    assert [p["corp_name"] for p in store.peers("264", "x")] == ["A2"]  # 종목코드 없는 회사는 제외


# ---------------------------------------------------------------- 데이터 관리 화면
def test_data_admin_page_and_permissions(tmp_path):
    app = make_app(tmp_path, PeerDart(), SITE_USERS="boss:pw-12345")
    member = app.test_client()
    assert member.get("/admin/data").status_code == 302  # 로그인 전
    admin = app.test_client()
    with admin.session_transaction() as s:
        s["csrf"] = "t"
    admin.post("/login", data={"username": "boss", "password": "pw-12345", "csrf_token": "t"})
    page = admin.get("/admin/data").get_data(as_text=True)
    assert "업종 정보 수집" in page and "아직 안 함" in page and "ECOS_API_KEY" in page
    with admin.session_transaction() as s:
        s["csrf"] = "t"
    admin.post("/admin/data/industry-map", data={"csrf_token": "t"})
    page = admin.get("/admin/data").get_data(as_text=True)
    assert "완료" in page and "8곳" in page


def test_demo_company_pages_show_industry_context(demo_app):
    client = demo_app.test_client()
    bad = client.get("/company/99000002").get_data(as_text=True)
    assert "업황 둔화" in bad and "회사는 업종 안에서도 하위권" in bad and "가상 기업" in bad
    good = client.get("/company/99000001").get_data(as_text=True)
    assert "업종 상위 25%(좋음)" in good and "거시경제 지표" in good and "예시 값" in good
    assert "데이터 관리" in client.get("/admin/data").get_data(as_text=True)


def test_no_data_error_skips_company_in_map(tmp_path):
    class Missing(PeerDart):
        def get_company(self, corp_code):
            if corp_code == "00000101":
                raise NoDataError("013")
            return super().get_company(corp_code)
    app = make_app(tmp_path, Missing())
    assert app.extensions["industry"].run_map_job(sleep=lambda _s: None)["status"] == "done"
    assert "00000101" not in app.extensions["data_store"].mapped_codes()
