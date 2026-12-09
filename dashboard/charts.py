"""Server-rendered SVG charts (no JS library, works offline on the NAS).

Marks follow the dataviz spec: bars <= 24px thick, 4px rounded data-end and
square at the baseline, 2px surface gap between stacked segments, hairline
gridlines, text in text inks (never series colours), clean y ticks.
Every segment carries data-tip for the hover tooltip.
"""
from html import escape
from math import ceil, log10

INK, INK2 = "#191919", "#666666"
GRID, BASE = "#e7e7e7", "#c2c2c2"
SURFACE = "#ffffff"
FONT = 'font-family="system-ui,-apple-system,Segoe UI,sans-serif"'


def money(v):
    return f"{v:,.2f}"


def nice_max(v, ticks=4):
    """Round the axis top up to a clean step; returns (top, step)."""
    if v <= 0:
        return 1, 0.25
    raw = v / ticks
    mag = 10 ** int(log10(raw)) if raw >= 1 else 10 ** (int(log10(raw)) - 1)
    for m in (1, 2, 2.5, 5, 10):
        step = m * mag
        if step >= raw:
            break
    return step * ceil(v / step), step


def tick_label(v):
    return f"{v/1000:,.0f}K" if v >= 10000 else (f"{v:,.0f}" if v >= 10 or v == int(v) else f"{v:,.1f}")


def _col_path(x, y, w, h, round_top):
    """Column segment; only the data-end (top) is rounded, 4px."""
    if h <= 0:
        return ""
    r = min(4, w / 2, h) if round_top else 0
    return (f"M{x:.1f},{y + h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} "
            f"H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} V{y + h:.1f} Z")


def _bar_path(x, y, w, h, round_end):
    """Horizontal bar segment; only the data-end (right) is rounded, 4px."""
    if w <= 0:
        return ""
    r = min(4, h / 2, w) if round_end else 0
    return (f"M{x:.1f},{y:.1f} H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} "
            f"V{y + h - r:.1f} Q{x + w:.1f},{y + h:.1f} {x + w - r:.1f},{y + h:.1f} H{x:.1f} Z")


def stacked_columns(labels, series, title, unit="USD", height=260):
    """labels: x categories; series: [(name, colour, [values])] bottom->top."""
    n = len(labels)
    W, left, right, top, bottom = 1180, 52, 12, 22, 34
    pw, ph = W - left - right, height - top - bottom
    totals = [sum(s[2][i] for s in series) for i in range(n)]
    ymax, step = nice_max(max(totals or [0]) * 1.08)
    band = pw / max(n, 1)
    bw = min(24, band * 0.6)
    y = lambda v: top + ph - v / ymax * ph  # noqa: E731
    o = [f'<svg viewBox="0 0 {W} {height}" class="chart" role="img" aria-label="{escape(title)}" {FONT}>']
    t = 0.0
    while t <= ymax + 1e-9:
        yy = y(t)
        o.append(f'<line x1="{left}" x2="{W - right}" y1="{yy:.1f}" y2="{yy:.1f}" '
                 f'stroke="{GRID if t else BASE}" stroke-width="1"/>')
        o.append(f'<text x="{left - 8}" y="{yy + 4:.1f}" text-anchor="end" font-size="11" '
                 f'fill="{INK2}" style="font-variant-numeric:tabular-nums">{tick_label(t)}</text>')
        t += step
    for i, lab in enumerate(labels):
        cx = left + band * i + band / 2
        x = cx - bw / 2
        acc = 0.0
        visible = [k for k, s in enumerate(series) if s[2][i] > 0]
        for k, (name, colour, vals) in enumerate(series):
            v = vals[i]
            if v <= 0:
                continue
            y0, y1 = y(acc), y(acc + v)
            is_top = k == visible[-1]
            gap = 0 if k == visible[0] else 2  # 2px surface gap between segments
            h = max(y0 - y1 - gap, 0.5)
            tip = f"{lab} · {name}: {money(v)} {unit}"
            o.append(f'<path d="{_col_path(x, y1, bw, h, is_top)}" fill="{colour}" '
                     f'data-tip="{escape(tip)}"/>')
            acc += v
        if totals[i] > 0:
            o.append(f'<text x="{cx:.1f}" y="{y(totals[i]) - 6:.1f}" text-anchor="middle" font-size="11" '
                     f'fill="{INK}" style="font-variant-numeric:tabular-nums">{money(totals[i])}</text>')
        o.append(f'<text x="{cx:.1f}" y="{height - 12}" text-anchor="middle" font-size="11" '
                 f'fill="{INK2}">{escape(lab)}</text>')
    o.append("</svg>")
    return "".join(o)


def stacked_bars(labels, series, title, unit="USD", label_w=190):
    """Horizontal stacked bars, one row per label, sorted by caller."""
    n = len(labels)
    row, W, right, top = 30, 1180, 70, 6
    height = top + row * n + 6
    pw = W - label_w - right
    totals = [sum(s[2][i] for s in series) for i in range(n)]
    xmax = max(totals or [1]) or 1
    bh = 20
    o = [f'<svg viewBox="0 0 {W} {height}" class="chart" role="img" aria-label="{escape(title)}" {FONT}>',
         f'<line x1="{label_w}" x2="{label_w}" y1="{top}" y2="{height - 6}" stroke="{BASE}" stroke-width="1"/>']
    for i, lab in enumerate(labels):
        yy = top + row * i + (row - bh) / 2
        o.append(f'<text x="{label_w - 10}" y="{yy + bh / 2 + 4:.1f}" text-anchor="end" font-size="12" '
                 f'fill="{INK}">{escape(lab)}</text>')
        acc = 0.0
        visible = [k for k, s in enumerate(series) if s[2][i] > 0]
        for k, (name, colour, vals) in enumerate(series):
            v = vals[i]
            if v <= 0:
                continue
            x0 = label_w + acc / xmax * pw
            gap = 0 if k == visible[0] else 2
            w = max(v / xmax * pw - gap, 0.5)
            tip = f"{lab} · {name}: {money(v)} {unit}"
            o.append(f'<path d="{_bar_path(x0 + gap, yy, w, bh, k == visible[-1])}" fill="{colour}" '
                     f'data-tip="{escape(tip)}"/>')
            acc += v
        o.append(f'<text x="{label_w + totals[i] / xmax * pw + 8:.1f}" y="{yy + bh / 2 + 4:.1f}" '
                 f'font-size="11" fill="{INK}" style="font-variant-numeric:tabular-nums">{money(totals[i])}</text>')
    o.append("</svg>")
    return "".join(o)
