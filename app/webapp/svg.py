# -*- coding: utf-8 -*-
"""SVG 图表构建器与格式化工具（自 web/app.py 机械移植）。
服务端渲染内联 SVG + data-chart 交互属性，模板侧 .ichart JS 消费。"""
import colorsys as _cs
import html as _html
import json as _json
import re

SENT_SPLIT = re.compile(r"[。！？!?；;]+")

SERIES_PALETTE = ["#2563eb", "#16a34a", "#d97706", "#dc2626", "#7c3aed",
                  "#0891b2", "#db2777", "#65a30d", "#ea580c", "#64748b"]
# 行业多达 31 个，主色之外按 HSL 均匀生成补充色
for _i in range(10, 33):
    _h = (_i * 137.5) % 360  # 黄金角散布
    _r, _g, _b = _cs.hls_to_rgb(_h / 360, 0.45, 0.62)
    SERIES_PALETTE.append(f"#{int(_r*255):02x}{int(_g*255):02x}{int(_b*255):02x}")


def fmt_num(v, nd=2, suffix=""):
    if v is None or v == "":
        return "—"
    try:
        return f"{float(v):,.{nd}f}{suffix}"
    except Exception:
        return "—"


def fmt_pct(v, nd=2):
    if v is None or v == "":
        return "—"
    try:
        return f"{float(v):+.{nd}f}%"
    except Exception:
        return "—"


def safe_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fmt_mv(v):
    """万元 → 亿元"""
    if v is None:
        return "—"
    return f"{v / 10000:,.2f}亿"


def fl_num(v, nd=2):
    return fmt_num(v, nd)


def fl_pct(v):
    return fmt_pct(v)


def fl_fmt_ret(v):
    """收益着色显示：None→—，正红负绿（模板内函数式调用）"""
    if v is None:
        return "—"
    from markupsafe import Markup
    cls = "pos" if v > 0 else ("neg" if v < 0 else "")
    return Markup(f'<span class="{cls}">{v:+.2f}%</span>')


def _slice_years(dates, *series, years=3):
    """按自然年切尾部区间（ISO 日期字符串直接比较）；历史不足 N 年返回 None"""
    ey, em, ed = dates[-1].split("-")
    cutoff = f"{int(ey) - years}-{em}-{ed}"
    i = next((k for k, d in enumerate(dates) if d >= cutoff), None)
    if not i:
        return None
    return [s[i:] for s in (dates, *series)]


def _rebase100(*pcts_series):
    """收益率%（相对成立起点）→ 区间起点=100 的累计净值序列。

    公共锚点 = 全部序列均有值的第一个时点，各序列除以自身锚点值 ×100，
    保证三条线在同一时点归一、可直接比较相对表现。"""
    n = len(pcts_series[0])
    a = next((i for i in range(n)
              if all(s[i] is not None for s in pcts_series)), None)
    if a is None:
        return pcts_series
    return tuple(
        [None if v is None else round((1 + v / 100) / (1 + s[a] / 100) * 100, 2)
         for v in s]
        for s in pcts_series)


def stacked_bars_svg(dates, series, width=860, height=230, max_bars=42,
                     normalize=False):
    """堆叠柱状图：series = [(名称, [值...]), ...]，值为绝对量(%)；
    normalize=True 时每期归一化为合计 100%"""
    n = len(dates)
    if n == 0 or not series:
        return ""
    if normalize:
        series = [(name, [None if v is None else v for v in vals])
                  for name, vals in series]
    step = max(1, n // max_bars)
    idx = list(range(0, n, step))
    nb = len(idx)
    slot = width / nb
    bw = max(slot * 0.7, 2)
    if normalize:
        tops = [100.0 if sum(s[1][i] or 0 for s in series) > 0 else 0
                for i in idx]
        ymax = 100.0
    else:
        tops = [sum(s[1][i] or 0 for s in series) for i in idx]
        ymax = max(tops) if max(tops) > 0 else 1
    ymax *= 1.08
    pad_l, pad_b = 40, 18
    h_plot = height - pad_b - 8
    parts = [f'<svg viewBox="0 0 {width} {height}" class="chart">']
    for gi in range(1, 4):  # 网格线
        gy = 8 + h_plot * gi / 4
        parts.append(f'<line x1="{pad_l}" y1="{gy:.0f}" x2="{width}" y2="{gy:.0f}" stroke="#eee"/>')
        parts.append(f'<text x="2" y="{gy+3:.0f}" font-size="9" fill="#999">{ymax*(1-gi/4):.0f}%</text>')
    for bi, i in enumerate(idx):
        x = pad_l + (width - pad_l) * bi / nb + (slot - bw) / 2
        y0 = 8 + h_plot
        tot = sum(s[1][i] or 0 for s in series)
        scale = (100.0 / tot) if (normalize and tot > 0) else 1.0
        for si, (_, vals) in enumerate(series):
            v = (vals[i] or 0) * scale
            hh = v / ymax * h_plot
            y0 -= hh
            if hh > 0.3:
                parts.append(f'<rect x="{x:.1f}" y="{y0:.1f}" width="{bw:.1f}" height="{hh:.1f}" fill="{SERIES_PALETTE[si % len(SERIES_PALETTE)]}"/>')
    # x 轴首尾日期
    parts.append(f'<text x="{pad_l}" y="{height-4}" font-size="9" fill="#999">{dates[idx[0]]}</text>')
    parts.append(f'<text x="{width}" y="{height-4}" font-size="9" fill="#999" text-anchor="end">{dates[idx[-1]]}</text>')
    parts.append('</svg>')
    # 图例：名称 + 最新值（normalize 时显示归一后占比）
    leg = []
    tot_last = sum(s[1][-1] or 0 for s in series)
    for si, (name, vals) in enumerate(series):
        last = vals[-1] or 0
        if normalize and tot_last > 0:
            last = last / tot_last * 100
        leg.append(f'<span style="color:{SERIES_PALETTE[si % len(SERIES_PALETTE)]}">■</span> {name} {last:.1f}%')
    # 交互数据（鼠标悬停 tooltip 用）
    payload = {"kind": "stacked", "normalize": normalize,
               "dates": [dates[i] for i in idx],
               "series": [[nm, [vs[i] for i in idx]] for nm, vs in series]}
    attr = _html.escape(_json.dumps(payload, ensure_ascii=False), quote=True)
    return (f'<div class="ichart" data-chart="{attr}">' + "".join(parts)
            + f'<div class="sub" style="font-size:11px;margin-top:2px">{" &nbsp; ".join(leg)}</div></div>')


def tsline_svg(dates, series, width=860, height=180, ref=None, ymin=None, ymax=None):
    """通用时序折线：series = [(名称, [值...]), ...]，不假设起点 1；ref=参考线值"""
    vals_all = [v for _, vs in series for v in vs if v is not None]
    if not vals_all:
        return ""
    lo = ymin if ymin is not None else min(vals_all)
    hi = ymax if ymax is not None else max(vals_all)
    if ref is not None:
        lo = min(lo, ref); hi = max(hi, ref)
    span = (hi - lo) or 1
    lo -= span * 0.06; hi += span * 0.06; span = hi - lo
    pad_l, pad_b = 40, 16
    n = len(dates)
    h_plot = height - pad_b - 8

    def pts(vs):
        p = []
        for i, v in enumerate(vs):
            if v is None:
                continue
            x = pad_l + (width - pad_l - 4) * i / max(n - 1, 1)
            y = 8 + h_plot * (1 - (v - lo) / span)
            p.append(f"{x:.0f},{y:.0f}")
        return " ".join(p)

    parts = [f'<svg viewBox="0 0 {width} {height}" class="chart">']
    for gi in range(1, 4):
        gy = 8 + h_plot * gi / 4
        parts.append(f'<line x1="{pad_l}" y1="{gy:.0f}" x2="{width}" y2="{gy:.0f}" stroke="#eee"/>')
        parts.append(f'<text x="2" y="{gy+3:.0f}" font-size="9" fill="#999">{hi - span*gi/4:.0f}</text>')
    if ref is not None:
        ry = 8 + h_plot * (1 - (ref - lo) / span)
        parts.append(f'<line x1="{pad_l}" y1="{ry:.0f}" x2="{width}" y2="{ry:.0f}" stroke="#999" stroke-dasharray="4 3"/>')
    for si, (name, vs) in enumerate(series):
        c = SERIES_PALETTE[si % len(SERIES_PALETTE)]
        parts.append(f'<polyline fill="none" stroke="{c}" stroke-width="1.8" points="{pts(vs)}"/>')
        lv = next((v for v in reversed(vs) if v is not None), None)
        if lv is not None:
            ly = 8 + h_plot * (1 - (lv - lo) / span)
            parts.append(f'<text x="{width-4}" y="{ly-4:.0f}" font-size="10" fill="{c}" text-anchor="end">{name} {lv:.1f}</text>')
    parts.append(f'<text x="{pad_l}" y="{height-3}" font-size="9" fill="#999">{dates[0]}</text>')
    parts.append(f'<text x="{width}" y="{height-3}" font-size="9" fill="#999" text-anchor="end">{dates[-1]}</text>')
    parts.append('</svg>')
    payload = {"kind": "line", "dates": list(dates),
               "series": [[nm, list(vs)] for nm, vs in series]}
    attr = _html.escape(_json.dumps(payload, ensure_ascii=False), quote=True)
    return f'<div class="ichart" data-chart="{attr}">' + "".join(parts) + '</div>'


def thin(dates, *series, keep=120):
    """时序抽稀"""
    n = len(dates)
    if n <= keep:
        return (dates, *series)
    step = max(1, n // keep)
    idx = list(range(0, n, step))
    if idx[-1] != n - 1:
        idx.append(n - 1)
    return ([dates[i] for i in idx],
            *[[s[i] for i in idx] for s in series])


def split_sentences(text, min_len=10):
    """把整段观点原文按句号/分号切分为要点列表（N2）"""
    if not text:
        return []
    out = []
    for s in SENT_SPLIT.split(text):
        s = s.strip().strip("，,、 ")
        if len(s) >= min_len:
            out.append(s)
    return out


def sparkline_svg(series, w=640, h=160, pad=8, color1="#0b4fa8", color2="#94a3b8"):
    """生成 SVG 折线图（组合 vs 基准），series=[(dates, vals, label)]"""
    if not series:
        return ""
    n = len(series[0][1])
    allv = [v for _, vals, _ in series for v in vals if v is not None]
    lo, hi = min(allv), max(allv)
    rng = hi - lo or 1
    step = (w - 2 * pad) / (n - 1 or 1)

    def pts(vals):
        return " ".join(
            f"{pad + i * step:.1f},{h - pad - (v - lo) / rng * (h - 2 * pad):.1f}"
            for i, v in enumerate(vals) if v is not None
        )

    parts = [f'<svg viewBox="0 0 {w} {h}" style="width:100%;height:auto;display:block" xmlns="http://www.w3.org/2000/svg">']
    parts.append(f'<line x1="{pad}" y1="{h - pad - (1 - lo) / rng * (h - 2 * pad):.1f}" x2="{w - pad}" y2="{h - pad - (1 - lo) / rng * (h - 2 * pad):.1f}" stroke="#e5e7eb" stroke-dasharray="3 3"/>')
    colors = [color1, color2, "#d97706"]
    for i, (_, vals, label) in enumerate(series):
        parts.append(f'<polyline fill="none" stroke="{colors[i % len(colors)]}" stroke-width="2" points="{pts(vals)}"/>')
    # 末点标注
    for i, (_, vals, label) in enumerate(series):
        v = vals[-1]
        if v is None:
            continue
        x = w - pad
        y = h - pad - (v - lo) / rng * (h - 2 * pad)
        pct = (v - 1) * 100
        parts.append(f'<text x="{x - 4}" y="{y - 6}" font-size="11" fill="{colors[i % len(colors)]}" text-anchor="end">{label} {pct:+.1f}%</text>')
    parts.append(f'<text x="{pad}" y="{h - 2}" font-size="10" fill="#9ca3af">{series[0][0][0]}</text>')
    parts.append(f'<text x="{w - pad}" y="{h - 2}" font-size="10" fill="#9ca3af" text-anchor="end">{series[0][0][-1]}</text>')
    parts.append("</svg>")
    return "".join(parts)
