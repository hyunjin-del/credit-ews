"""조기경보 '→' 화살표가 숫자·내용이 있는 줄로 이어지는지 확인합니다."""
import re

from app.early_warning import RuleResult
from app.jump import rule_targets

from .test_savings import SAVINGS, FakeKdic, data_4q, fin_app


def _rule(rid, evidence=()):
    r = RuleResult(rid, "재무", rid, "기준")
    r.evidence = list(evidence)
    return r


def test_financial_rules_go_to_ratio_rows():
    t = rule_targets([_rule("R1"), _rule("R2"), _rule("R3")], has_analysis=True)
    assert t["R1"]["href"] == "#item-total_equity"
    assert t["R2"]["href"] == "#ratio-interest_coverage"
    assert t["R3"]["href"] == "#ratio-debt_ratio"


def test_without_financials_falls_back_to_rules_table():
    t = rule_targets([_rule("R3"), _rule("S1")], has_analysis=False)
    assert t["R3"]["href"] == "#rule-R3" and t["S1"]["href"] == "#rule-S1"


def test_disclosure_rule_goes_to_first_listed_filing():
    r = _rule("R7", [{"label": "a", "rcept_no": "111"}, {"label": "b", "rcept_no": "222"}])
    assert rule_targets([r], has_analysis=True, filing_ids={"222"})["R7"]["href"] == "#filing-222"
    # 근거 공시가 목록(최근 12개월)에 없으면 점검 결과 표로
    assert rule_targets([r], has_analysis=True, filing_ids=set())["R7"]["href"] == "#rule-R7"


def test_savings_rules_go_to_indicator_rows():
    t = rule_targets([_rule("S1"), _rule("S5")], has_analysis=False, savings_keys=["bisTotCptRto", "lqdtRto"])
    assert t["S1"]["href"] == "#sbrow-bisTotCptRto" and t["S5"]["href"] == "#sbrow-lqdtRto"


def _alert_hrefs(html):
    alerts = html.split('class="card alerts-card"')[1].split("</section>")[0]
    return re.findall(r'class="jump" href="#([^"]+)"', alerts)


def test_demo_company_every_alert_has_arrow_to_existing_row(demo_app):
    html = demo_app.test_client().get("/company/99000002").get_data(as_text=True)
    hrefs = _alert_hrefs(html)
    assert hrefs and len(hrefs) == html.split('class="card alerts-card"')[1].split("</ul>")[0].count("<li ")
    for h in hrefs:
        assert f'id="{h}"' in html  # 화살표가 가리키는 줄이 화면에 실제로 있음
    assert "ratio-interest_coverage" in hrefs  # 재무 경보는 재무비율 줄로
    assert "app.js" in html


def test_disclosure_alert_marks_its_filing_rows(demo_app):
    html = demo_app.test_client().get("/company/99000002").get_data(as_text=True)
    filing = [h for h in _alert_hrefs(html) if h.startswith("filing-")]
    assert filing  # 전환사채 등 공시 경보 → 공시 줄
    row = re.search(rf'<tr id="{filing[0]}" data-jump-rule="([^"]+)"', html)
    assert row and re.fullmatch(r"(R\d+ ?)+", row.group(1))


def test_savings_alert_goes_to_indicator_row(tmp_path):
    app = fin_app(tmp_path, FakeKdic(data_4q({"bisTotCptRto": "7.2"})))  # BIS 규제비율 미만 → S1 경고
    html = app.test_client().get(f"/company/{SAVINGS}").get_data(as_text=True)
    hrefs = _alert_hrefs(html)
    assert "sbrow-bisTotCptRto" in hrefs
    for h in hrefs:
        assert f'id="{h}"' in html
