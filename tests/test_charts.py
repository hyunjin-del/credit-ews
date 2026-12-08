"""차트 그림(SVG)이 이상한 값에서도 깨지지 않는지 확인하는 테스트입니다."""
from app.charts import _nice_ticks, ratio_chart


def test_ticks_include_zero_and_reference_line():
    ticks = _nice_ticks([294, 396, 687], ref=200)
    assert ticks[0] <= 0 and ticks[-1] >= 687
    assert all(float(t).is_integer() for t in ticks)  # 769 같은 어색한 눈금 없음


def test_negative_values_get_room_below_zero():
    ticks = _nice_ticks([-60, -180, -240], ref=None)
    assert ticks[0] < -240 and ticks[-1] >= 0


def test_chart_with_no_values_shows_message():
    svg = ratio_chart("이자보상배율", "배", ["2023", "2024"], [None, None])
    assert "<svg" in svg and "계산할 수 있는 값이 없습니다" in svg


def test_chart_title_is_escaped():
    svg = ratio_chart("<b>x</b>", "%", ["2025"], [1.0])
    assert "<b>x</b>" not in svg
