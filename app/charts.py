"""재무비율 추이 차트를 SVG 그림으로 그리는 파일입니다.

외부 차트 라이브러리 없이 서버에서 바로 그림을 만들기 때문에, 인터넷 연결이 없어도 차트가 보입니다.
"""
import math

from markupsafe import Markup, escape

WIDTH, HEIGHT = 480, 220
PAD_LEFT, PAD_RIGHT, PAD_TOP, PAD_BOTTOM = 56, 16, 36, 30
ACCENT, NEG, GRID, AXIS, TEXT, MUTED = "#2f5bea", "#c0392b", "#eef0f3", "#c9ced6", "#1b1f27", "#6b7280"


def _nice_ticks(values: list[float], ref: float | None) -> list[float]:
    """세로축 눈금을 1·2·2.5·5 단위의 보기 좋은 숫자로 정합니다(0과 기준선을 항상 포함)."""
    pts = [v for v in values if v is not None] + [0.0] + ([ref] if ref is not None else [])
    lo, hi = min(pts), max(pts)
    if lo == hi:
        hi = lo + 1
    span = hi - lo
    hi += span * 0.12                 # 점 위에 숫자를 쓸 여백
    lo -= span * 0.10 if lo < 0 else 0
    raw_step = (hi - lo) / 4
    magnitude = 10 ** math.floor(math.log10(raw_step))
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw_step)
    start, end = math.floor(lo / step) * step, math.ceil(hi / step) * step
    count = round((end - start) / step)
    return [start + step * k for k in range(count + 1)]


def _fmt(v: float, unit: str) -> str:
    if abs(v) < 1e-9:
        return "0"
    if unit in ("억 원",):
        return f"{v:,.0f}"
    return f"{v:,.1f}" if abs(v) < 100 else f"{v:,.0f}"


def _fmt_tick(v: float) -> str:
    if abs(v) < 1e-9:
        return "0"
    return f"{v:,.0f}" if float(v).is_integer() else f"{v:,.1f}"


def ratio_chart(title: str, unit: str, years: list[str], values: list[float | None],
                kind: str = "line", ref: float | None = None, ref_label: str = "") -> Markup:
    """한 가지 비율의 연도별 추이를 그립니다.

    kind: "line"(꺾은선) 또는 "bar"(막대). ref: 기준선 값(예: 이자보상배율 1배).
    """
    ticks = _nice_ticks(values, ref)
    lo, hi = ticks[0], ticks[-1]
    plot_w = WIDTH - PAD_LEFT - PAD_RIGHT
    plot_h = HEIGHT - PAD_TOP - PAD_BOTTOM
    n = max(len(years), 1)
    step = plot_w / n

    def x(i: int) -> float:
        return PAD_LEFT + step * (i + 0.5)

    def y(v: float) -> float:
        return PAD_TOP + (hi - v) / (hi - lo) * plot_h

    parts = [
        f'<svg viewBox="0 0 {WIDTH} {HEIGHT}" role="img" aria-label="{escape(title)} 추이" '
        f'xmlns="http://www.w3.org/2000/svg" font-family="inherit">',
        f'<text x="{PAD_LEFT - 44}" y="18" font-size="13" font-weight="600" fill="{TEXT}">'
        f'{escape(title)} <tspan fill="{MUTED}" font-weight="400">({escape(unit)})</tspan></text>',
    ]

    # 가로 눈금선
    for v in ticks:
        yy = y(v)
        parts.append(f'<line x1="{PAD_LEFT}" x2="{WIDTH - PAD_RIGHT}" y1="{yy:.1f}" y2="{yy:.1f}" stroke="{GRID}"/>')
        parts.append(f'<text x="{PAD_LEFT - 8}" y="{yy + 4:.1f}" font-size="11" text-anchor="end" fill="{MUTED}">{_fmt_tick(v)}</text>')

    # 0선
    if lo < 0 < hi:
        parts.append(f'<line x1="{PAD_LEFT}" x2="{WIDTH - PAD_RIGHT}" y1="{y(0):.1f}" y2="{y(0):.1f}" stroke="{AXIS}"/>')

    # 기준선(점선)
    if ref is not None:
        parts.append(f'<line x1="{PAD_LEFT}" x2="{WIDTH - PAD_RIGHT}" y1="{y(ref):.1f}" y2="{y(ref):.1f}" '
                     f'stroke="{MUTED}" stroke-dasharray="4 4"/>')
        if ref_label:
            parts.append(f'<text x="{WIDTH - PAD_RIGHT}" y="{y(ref) - 5:.1f}" font-size="11" text-anchor="end" '
                         f'fill="{MUTED}">{escape(ref_label)}</text>')

    # 연도 라벨
    for i, yr in enumerate(years):
        parts.append(f'<text x="{x(i):.1f}" y="{HEIGHT - 8}" font-size="11" text-anchor="middle" fill="{MUTED}">{escape(yr)}</text>')

    if kind == "bar":
        bw = min(48.0, step * 0.5)
        for i, v in enumerate(values):
            if v is None:
                continue
            top, bottom = (y(v), y(0)) if v >= 0 else (y(0), y(v))
            color = NEG if v < 0 else ACCENT
            parts.append(f'<rect x="{x(i) - bw / 2:.1f}" y="{top:.1f}" width="{bw:.1f}" height="{max(bottom - top, 1):.1f}" rx="3" fill="{color}"/>')
            label_y = top - 6 if v >= 0 else bottom + 14
            parts.append(f'<text x="{x(i):.1f}" y="{label_y:.1f}" font-size="11" text-anchor="middle" fill="{color}">{_fmt(v, unit)}</text>')
    else:
        pts = [(x(i), y(v), v) for i, v in enumerate(values) if v is not None]
        if len(pts) > 1:
            path = " ".join(f"{'M' if j == 0 else 'L'}{px:.1f},{py:.1f}" for j, (px, py, _) in enumerate(pts))
            parts.append(f'<path d="{path}" fill="none" stroke="{ACCENT}" stroke-width="2"/>')
        for px, py, v in pts:
            color = NEG if v < 0 else ACCENT
            parts.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4" fill="#fff" stroke="{color}" stroke-width="2"/>')
            parts.append(f'<text x="{px:.1f}" y="{py - 9:.1f}" font-size="11" text-anchor="middle" fill="{color}">{_fmt(v, unit)}</text>')

    if all(v is None for v in values):
        parts.append(f'<text x="{WIDTH / 2}" y="{HEIGHT / 2}" font-size="12" text-anchor="middle" fill="{MUTED}">계산할 수 있는 값이 없습니다</text>')

    parts.append("</svg>")
    return Markup("".join(parts))
