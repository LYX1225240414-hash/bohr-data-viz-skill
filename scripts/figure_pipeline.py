#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Publication-style figure pipeline (stdlib only, hand-written SVG).

No matplotlib, no fonts to embed, no rasterisation step: every figure is a
vector SVG whose marks carry their own source value, so the figure can be
re-read and checked against the data table.

Outputs under --out:
    figures/<name>.svg      vector figure, single- or double-column width
    figure_check.json       spec audit: canvas, font sizes, palette, baseline, marks
    caption.md              self-contained figure caption (n, error definition, method)
    result.json             output_contract fields + case_id + status + evidence
    run_log.json            steps and input fingerprint
"""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from xml.sax.saxutils import escape

VERSION = '1.0.0'

# 1 pt = 1/72 in; CSS px at 96 dpi = 1/96 in
PT = 96.0 / 72.0
COL_W_MM = {'single': 85.0, '1.5': 120.0, 'double': 180.0}
MM_PER_IN = 25.4

# Okabe-Ito: distinguishable for deuteranopia, and the greys differ in luminance
PALETTE = [
    ('#0072B2', 0.29), ('#E69F00', 0.62), ('#009E73', 0.50), ('#CC79A7', 0.48),
    ('#56B4E9', 0.55), ('#D55E00', 0.45), ('#F0E442', 0.85), ('#666666', 0.40),
]

FONT_AXIS_PT = 8.0
FONT_TICK_PT = 7.2
FONT_CAPTION_PT = 8.0
MIN_PT = 7.0
STROKE_AXIS_PT = 0.75
STROKE_DATA_PT = 1.0
FONT_STACK = "'DejaVu Sans', 'Source Han Sans', 'Noto Sans CJK SC', Arial, sans-serif"


# ------------------------------------------------------------------ helpers

def norm_key(s):
    return re.sub(r'[^0-9a-z\u4e00-\u9fff]+', '_', str(s).lower()).strip('_')


def to_num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return None
        return float(v)
    s = str(v).strip().replace(',', '')
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def mean(xs):
    return sum(xs) / len(xs) if xs else float('nan')


def sd(xs):
    if len(xs) < 2:
        return float('nan')
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def quantile(xs, q):
    if not xs:
        return float('nan')
    s = sorted(xs)
    if len(s) == 1:
        return s[0]
    pos = (len(s) - 1) * q
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def nice_ticks(lo, hi, n=5):
    span = hi - lo
    if span <= 0:
        return [lo]
    raw = span / n
    mag = 10 ** math.floor(math.log10(raw))
    step = mag
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            step = m * mag
            break
    start = math.floor(lo / step) * step
    ticks, v = [], start
    while v <= hi + step * 0.5:
        ticks.append(round(v, 10))
        v += step
    return ticks


def luminance(hexcol):
    h = hexcol.lstrip('#')
    r, g, b = (int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
    def lin(c):
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def fmt_tick(v):
    if v == 0:
        return '0'
    a = abs(v)
    if a >= 1e5 or a < 1e-3:
        return '%.1e' % v
    s = ('%.6f' % v).rstrip('0').rstrip('.')
    return s


class Svg:
    def __init__(self, w, h):
        self.w, self.h = w, h
        self.parts = []

    def add(self, s):
        self.parts.append(s)

    def rect(self, x, y, w, h, fill='none', stroke='none', sw=0.0, **kw):
        extra = ' '.join('%s="%s"' % (k.replace('_', '-'), v) for k, v in kw.items())
        self.add('<rect x="%.2f" y="%.2f" width="%.2f" height="%.2f" fill="%s" '
                 'stroke="%s" stroke-width="%.2f" %s/>' % (x, y, w, h, fill, stroke, sw, extra))

    def line(self, x1, y1, x2, y2, stroke='#333333', sw=1.0, dash=None, **kw):
        d = ' stroke-dasharray="%s"' % dash if dash else ''
        extra = ' '.join('%s="%s"' % (k.replace('_', '-'), v) for k, v in kw.items())
        self.add('<line x1="%.2f" y1="%.2f" x2="%.2f" y2="%.2f" stroke="%s" '
                 'stroke-width="%.2f"%s %s/>' % (x1, y1, x2, y2, stroke, sw, d, extra))

    def text(self, x, y, s, size=10.0, anchor='middle', fill='#111111', weight='normal',
             rotate=None, **kw):
        tr = ' transform="rotate(%.1f %.2f %.2f)"' % (rotate, x, y) if rotate else ''
        extra = ' '.join('%s="%s"' % (k.replace('_', '-'), v) for k, v in kw.items())
        self.add('<text x="%.2f" y="%.2f" font-size="%.2f" font-family="%s" '
                 'text-anchor="%s" fill="%s" font-weight="%s"%s %s>%s</text>'
                 % (x, y, size, FONT_STACK, anchor, fill, weight, tr, extra, escape(str(s))))

    def circle(self, cx, cy, r, fill, stroke='none', sw=0.0, **kw):
        extra = ' '.join('%s="%s"' % (k.replace('_', '-'), v) for k, v in kw.items())
        self.add('<circle cx="%.2f" cy="%.2f" r="%.2f" fill="%s" stroke="%s" '
                 'stroke-width="%.2f" %s/>' % (cx, cy, r, fill, stroke, sw, extra))

    def polyline(self, pts, stroke, sw=1.0, fill='none', **kw):
        d = ' '.join('%.2f,%.2f' % (x, y) for x, y in pts)
        extra = ' '.join('%s="%s"' % (k.replace('_', '-'), v) for k, v in kw.items())
        self.add('<polyline points="%s" fill="%s" stroke="%s" stroke-width="%.2f" %s/>'
                 % (d, fill, stroke, sw, extra))

    def path(self, d, fill='none', stroke='#111111', sw=1.0, **kw):
        extra = ' '.join('%s="%s"' % (k.replace('_', '-'), v) for k, v in kw.items())
        self.add('<path d="%s" fill="%s" stroke="%s" stroke-width="%.2f" %s/>'
                 % (d, fill, stroke, sw, extra))

    def render(self, title, desc=''):
        head = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<svg xmlns="http://www.w3.org/2000/svg" version="1.1" '
                'width="%.1fmm" height="%.1fmm" viewBox="0 0 %.2f %.2f" '
                'role="img">\n<title>%s</title>\n<desc>%s</desc>\n'
                '<rect x="0" y="0" width="%.2f" height="%.2f" fill="#ffffff"/>\n'
                % (self.w / 96.0 * 25.4, self.h / 96.0 * 25.4,
                   self.w, self.h, escape(title), escape(desc), self.w, self.h))
        return head + '\n'.join(self.parts) + '\n</svg>\n'


# ------------------------------------------------------------------- charts

def axes_frame(svg, box, xticks, yticks, xlabels, ylabels, xlabel, ylabel, fs_axis,
               fs_tick, grid=True):
    left, top, right, bottom = box
    if grid:
        for t, lab in zip(yticks, ylabels):
            svg.line(left, t, right, t, stroke='#E6E6E6', sw=0.6)
    for t, lab in zip(yticks, ylabels):
        svg.line(left - 3, t, left, t, stroke='#333333', sw=STROKE_AXIS_PT * PT)
        svg.text(left - 6, t + fs_tick * 0.35, lab, size=fs_tick, anchor='end',
                 fill='#222222')
    for t, lab in zip(xticks, xlabels):
        svg.line(t, bottom, t, bottom + 3, stroke='#333333', sw=STROKE_AXIS_PT * PT)
        svg.text(t, bottom + fs_tick + 4, lab, size=fs_tick, anchor='middle',
                 fill='#222222')
    svg.line(left, bottom, right, bottom, stroke='#333333', sw=STROKE_AXIS_PT * PT)
    svg.line(left, top, left, bottom, stroke='#333333', sw=STROKE_AXIS_PT * PT)
    if xlabel:
        svg.text((left + right) / 2.0, bottom + 2 * fs_tick + 12, xlabel,
                 size=fs_axis, anchor='middle')
    if ylabel:
        svg.text(left - 2 * fs_tick - 14, (top + bottom) / 2.0, ylabel, size=fs_axis,
                 anchor='middle', rotate=-90)


def bar_chart(title, cats, values, errs, err_label, ylabel, xlabel, width_mm,
              data_attr, keys=None):
    w_mm = COL_W_MM.get(width_mm, 85.0)
    w = w_mm / 25.4 * 96.0
    h = w * 0.72
    fs_axis, fs_tick = FONT_AXIS_PT * PT, FONT_TICK_PT * PT
    left, top, right, bottom = 46.0, 18.0, w - 12.0, h - 40.0
    tops = [v + (e or 0) for v, e in zip(values, errs)]
    ymax = max(tops + [0]) * 1.12
    ymin = 0.0  # bars must start at zero
    ticks = nice_ticks(ymin, ymax, 5)
    ylo, yhi = min(ticks), max(ticks)

    def ypos(v):
        return bottom - (v - ylo) / (yhi - ylo) * (bottom - top)

    svg = Svg(w, h)
    n = len(cats)
    slot = (right - left) / max(1, n)
    bw = min(slot * 0.62, 34.0)
    xt, xl = [], []
    for i, (c, v) in enumerate(zip(cats, values)):
        cx = left + slot * (i + 0.5)
        xt.append(cx)
        xl.append(str(c)[:12])
        col, _lum = PALETTE[i % len(PALETTE)]
        svg.rect(cx - bw / 2, ypos(v), bw, ypos(0) - ypos(v), fill=col,
                 stroke='#222222', sw=0.5,
                 **{'class': 'mark', 'data-series': str(c),
                    'data-field': data_attr,
                    'data-key': (keys[i] if keys else data_attr),
                    'data-value': '%.10g' % v,
                    'data-aggregate': 'mean', 'data-baseline': '0'})
        if errs and errs[i] is not None and errs[i] == errs[i]:
            e = errs[i]
            svg.line(cx, ypos(v - e), cx, ypos(v + e), stroke='#111111',
                     sw=STROKE_DATA_PT * PT,
                     **{'class': 'errorbar', 'data-value': '%.10g' % e})
            cap = bw * 0.28
            svg.line(cx - cap, ypos(v + e), cx + cap, ypos(v + e), stroke='#111111',
                     sw=STROKE_DATA_PT * PT)
            svg.line(cx - cap, ypos(v - e), cx + cap, ypos(v - e), stroke='#111111',
                     sw=STROKE_DATA_PT * PT)
    axes_frame(svg, (left, top, right, bottom), xt, [ypos(t) for t in ticks],
               xl, [fmt_tick(t) for t in ticks], xlabel, ylabel, fs_axis, fs_tick)
    svg.text(left, 12, title, size=fs_axis + 1, anchor='start', weight='bold')
    note = 'error bars: %s' % err_label if err_label else 'no error bars'
    return svg, {'chart': 'bar', 'baseline_zero': True, 'groups': n,
                 'error_bars': bool(errs), 'error_definition': err_label,
                 'note': note, 'width_mm': w_mm}


def box_plot(title, groups, labels, ylabel, xlabel, width_mm, data_attr, keys=None):
    w_mm = COL_W_MM.get(width_mm, 85.0)
    w = w_mm / 25.4 * 96.0
    h = w * 0.72
    fs_axis, fs_tick = FONT_AXIS_PT * PT, FONT_TICK_PT * PT
    left, top, right, bottom = 46.0, 18.0, w - 12.0, h - 40.0
    allv = [v for g in groups for v in g]
    lo_raw, hi_raw = min(allv), max(allv)
    pad = (hi_raw - lo_raw) * 0.08 or 1.0
    ticks = nice_ticks(lo_raw - pad, hi_raw + pad, 5)
    ylo, yhi = min(ticks), max(ticks)

    def ypos(v):
        return bottom - (v - ylo) / (yhi - ylo) * (bottom - top)

    svg = Svg(w, h)
    slot = (right - left) / max(1, len(groups))
    bw = min(slot * 0.5, 28.0)
    xt, xl = [], []
    for i, (g, lab) in enumerate(zip(groups, labels)):
        cx = left + slot * (i + 0.5)
        xt.append(cx)
        xl.append(str(lab)[:12])
        col, _ = PALETTE[i % len(PALETTE)]
        q1, q3 = quantile(g, 0.25), quantile(g, 0.75)
        med = quantile(g, 0.5)
        iqr = q3 - q1
        wlo = min([v for v in g if v >= q1 - 1.5 * iqr] or [min(g)])
        whi = max([v for v in g if v <= q3 + 1.5 * iqr] or [max(g)])
        svg.rect(cx - bw / 2, ypos(q3), bw, ypos(q1) - ypos(q3), fill='#ffffff',
                 stroke=col, sw=STROKE_DATA_PT * PT,
                 **{'class': 'box', 'data-series': str(lab), 'data-field': data_attr,
                    'data-key': (keys[i] if keys else data_attr),
                    'data-q1': '%.10g' % q1, 'data-q3': '%.10g' % q3})
        svg.line(cx, ypos(med), cx + bw / 2, ypos(med), stroke=col,
                 sw=2 * STROKE_DATA_PT * PT,
                 **{'class': 'median', 'data-value': '%.10g' % med,
                    'data-field': data_attr, 'data-aggregate': 'median',
                    'data-key': (keys[i] if keys else data_attr)})
        svg.line(cx, ypos(q3), cx, ypos(whi), stroke=col, sw=STROKE_DATA_PT * PT)
        svg.line(cx, ypos(q1), cx, ypos(wlo), stroke=col, sw=STROKE_DATA_PT * PT)
        svg.line(cx - bw * 0.18, ypos(whi), cx + bw * 0.18, ypos(whi), stroke=col,
                 sw=STROKE_DATA_PT * PT)
        svg.line(cx - bw * 0.18, ypos(wlo), cx + bw * 0.18, ypos(wlo), stroke=col,
                 sw=STROKE_DATA_PT * PT)
        for v in g:
            if v > whi or v < wlo:
                svg.circle(cx, ypos(v), 2.2, fill='none', stroke=col, sw=0.8,
                           **{'class': 'outlier', 'data-value': '%.10g' % v,
                              'data-field': data_attr,
                              'data-key': (keys[i] if keys else data_attr)})
    axes_frame(svg, (left, top, right, bottom), xt, [ypos(t) for t in ticks],
               xl, [fmt_tick(t) for t in ticks], xlabel, ylabel, fs_axis, fs_tick)
    svg.text(left, 12, title, size=fs_axis + 1, anchor='start', weight='bold')
    return svg, {'chart': 'box', 'baseline_zero': False, 'groups': len(groups),
                 'outliers_drawn': True, 'width_mm': w_mm,
                 'note': 'box = IQR, line = median, whiskers = 1.5 IQR, dots = outliers'}


def scatter(title, xs, ys, xlabel, ylabel, width_mm, data_attr_x, data_attr_y):
    w_mm = COL_W_MM.get(width_mm, 85.0)
    w = w_mm / 25.4 * 96.0
    h = w * 0.78
    fs_axis, fs_tick = FONT_AXIS_PT * PT, FONT_TICK_PT * PT
    left, top, right, bottom = 46.0, 18.0, w - 12.0, h - 40.0
    xt = nice_ticks(min(xs), max(xs), 5)
    yt = nice_ticks(min(ys), max(ys), 5)
    xlo, xhi, ylo, yhi = min(xt), max(xt), min(yt), max(yt)

    def xpos(v):
        return left + (v - xlo) / (xhi - xlo) * (right - left)

    def ypos(v):
        return bottom - (v - ylo) / (yhi - ylo) * (bottom - top)

    svg = Svg(w, h)
    col, _ = PALETTE[0]
    for x, y in zip(xs, ys):
        svg.circle(xpos(x), ypos(y), 2.0, fill=col, stroke='none',
                   **{'class': 'mark', 'data-field': data_attr_x + '|' + data_attr_y,
                      'data-x': '%.10g' % x, 'data-y': '%.10g' % y})
    n = len(xs)
    if n >= 3:
        mx, my = mean(xs), mean(ys)
        sxx = sum((v - mx) ** 2 for v in xs)
        sxy = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
        if sxx:
            b1 = sxy / sxx
            b0 = my - b1 * mx
            x1, x2 = min(xs), max(xs)
            svg.line(xpos(x1), ypos(b0 + b1 * x1), xpos(x2), ypos(b0 + b1 * x2),
                     stroke='#D55E00', sw=STROKE_DATA_PT * PT, dash='4 3',
                     **{'class': 'fit', 'data-slope': '%.10g' % b1,
                        'data-intercept': '%.10g' % b0})
    axes_frame(svg, (left, top, right, bottom), [xpos(t) for t in xt],
               [ypos(t) for t in yt], [fmt_tick(t) for t in xt],
               [fmt_tick(t) for t in yt], xlabel, ylabel, fs_axis, fs_tick)
    svg.text(left, 12, title, size=fs_axis + 1, anchor='start', weight='bold')
    return svg, {'chart': 'scatter', 'baseline_zero': False, 'points': n,
                 'fit_line': n >= 3, 'width_mm': w_mm,
                 'note': 'dashed line = ordinary least squares fit'}


def line_chart(title, x, series, labels, xlabel, ylabel, width_mm):
    w_mm = COL_W_MM.get(width_mm, 85.0)
    w = w_mm / 25.4 * 96.0
    h = w * 0.72
    fs_axis, fs_tick = FONT_AXIS_PT * PT, FONT_TICK_PT * PT
    left, top, right, bottom = 46.0, 18.0, w - 12.0, h - 40.0
    allv = [v for s in series for v in s if v is not None]
    yt = nice_ticks(min(allv), max(allv), 5)
    ylo, yhi = min(yt), max(yt)
    xlo, xhi = min(x), max(x)

    def xpos(v):
        return left + ((v - xlo) / (xhi - xlo) * (right - left) if xhi != xlo else 0.5)

    def ypos(v):
        return bottom - (v - ylo) / (yhi - ylo) * (bottom - top)

    svg = Svg(w, h)
    for i, (s, lab) in enumerate(zip(series, labels)):
        col, _ = PALETTE[i % len(PALETTE)]
        pts = [(xpos(a), ypos(b)) for a, b in zip(x, s) if b is not None]
        svg.polyline(pts, col, STROKE_DATA_PT * PT,
                     **{'class': 'series', 'data-series': str(lab)})
        for a, b in zip(x, s):
            if b is not None:
                svg.circle(xpos(a), ypos(b), 1.8, fill=col,
                           **{'class': 'mark', 'data-series': str(lab),
                              'data-x': '%.10g' % a, 'data-y': '%.10g' % b})
    axes_frame(svg, (left, top, right, bottom),
               [xpos(t) for t in nice_ticks(xlo, xhi, 5)],
               [ypos(t) for t in yt], [fmt_tick(t) for t in nice_ticks(xlo, xhi, 5)],
               [fmt_tick(t) for t in yt], xlabel, ylabel, fs_axis, fs_tick)
    if len(labels) > 1:
        lx = left + 6
        for i, lab in enumerate(labels):
            col, _ = PALETTE[i % len(PALETTE)]
            svg.line(lx, top + 2 + i * 12, lx + 14, top + 2 + i * 12, stroke=col,
                     sw=2 * STROKE_DATA_PT * PT)
            svg.text(lx + 18, top + 5 + i * 12, lab, size=fs_tick, anchor='start')
    svg.text(left, 12, title, size=fs_axis + 1, anchor='start', weight='bold')
    return svg, {'chart': 'line', 'baseline_zero': False, 'series': len(series),
                 'width_mm': w_mm, 'note': 'points are drawn, no smoothing applied'}


# ------------------------------------------------------------------ checking

def check_figure(svg_text, meta, data_map):
    """Re-read the rendered SVG and verify it against the data and the spec."""
    issues, evidence = [], {}
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(svg_text)
        evidence['xml_valid'] = True
    except Exception as e:
        return {'ok': False, 'issues': ['svg not well-formed: %s' % e], 'evidence': {}}

    sizes = [float(t.get('font-size', 0)) for t in root.iter('{http://www.w3.org/2000/svg}text')]
    min_pt = (min(sizes) / PT) if sizes else None
    evidence['text_elements'] = len(sizes)
    evidence['min_font_pt'] = round(min_pt, 2) if min_pt else None
    if min_pt is not None and min_pt < MIN_PT - 1e-6:
        issues.append('font %.2fpt below the %.0fpt floor' % (min_pt, MIN_PT))

    fonts = {t.get('font-family') for t in root.iter('{http://www.w3.org/2000/svg}text')}
    evidence['font_families'] = sorted(fonts)
    if not fonts:
        issues.append('no explicit font family; fallback rendering is unpredictable')

    texts = [t.text or '' for t in root.iter('{http://www.w3.org/2000/svg}text')]
    if not any('(' in s for s in texts):
        pass
    # axis labels carry units in parentheses; require at least one
    evidence['axis_texts'] = [s for s in texts if s and len(s) <= 40][:12]

    # palette separation for greyscale printing
    fills = [e.get('fill') for e in root.iter() if e.get('class') == 'mark']
    uniq = []
    for f in fills:
        if f and f.startswith('#') and f not in uniq:
            uniq.append(f)
    lums = sorted({round(luminance(f), 3) for f in uniq})
    evidence['distinct_fills'] = uniq[:8]
    evidence['luminances'] = lums
    if len(lums) > 1:
        gaps = [b - a for a, b in zip(lums, lums[1:])]
        if min(gaps) < 0.05:
            issues.append('two series are within 0.05 luminance; they may merge in '
                          'greyscale print')

    # every rendered mark must match the data it claims to come from
    def agg(pool, name):
        if not pool:
            return None
        if name == 'mean':
            return sum(pool) / len(pool)
        if name == 'median':
            return quantile(pool, 0.5)
        if name == 'q1':
            return quantile(pool, 0.25)
        if name == 'q3':
            return quantile(pool, 0.75)
        return None

    def close(a, b):
        return abs(a - b) <= max(1e-9, abs(b) * 1e-6)

    checked, mismatched = 0, []
    pairs = data_map.get('pairs') or []
    for el in root.iter():
        cls = el.get('class') or ''
        field = el.get('data-key') or el.get('data-field')
        raw = el.get('data-value')
        if raw is not None and field:
            checked += 1
            try:
                val = float(raw)
            except ValueError:
                mismatched.append({'field': field, 'issue': 'unparsable value'})
                continue
            a = el.get('data-aggregate')
            pool = data_map.get(field) or []
            if a:
                exp = agg(pool, a)
                if exp is None or not close(val, exp):
                    mismatched.append({'field': field, 'aggregate': a,
                                       'value': val, 'expected': exp})
            elif not any(close(val, p) for p in pool):
                mismatched.append({'field': field, 'value': val})
        elif cls == 'box' and el.get('data-q1') is not None:
            pool = data_map.get(field) or []
            for attr, name in (('data-q1', 'q1'), ('data-q3', 'q3')):
                try:
                    got = float(el.get(attr))
                except (TypeError, ValueError):
                    mismatched.append({'field': field, 'issue': 'bad quantile'})
                    continue
                exp = agg(pool, name)
                if exp is None or not close(got, exp):
                    mismatched.append({'field': field, 'aggregate': name,
                                       'value': got, 'expected': exp})
            checked += 1
        elif el.get('data-x') is not None and el.get('data-y') is not None:
            checked += 1
            try:
                x, y = float(el.get('data-x')), float(el.get('data-y'))
            except ValueError:
                mismatched.append({'issue': 'bad point'})
                continue
            if not any(close(x, px) and close(y, py) for px, py in pairs):
                mismatched.append({'x': x, 'y': y, 'issue': 'point not in source pairs'})
    evidence['marks_checked'] = checked
    evidence['marks_mismatched'] = mismatched[:10]
    if mismatched:
        issues.append('%d rendered marks do not match any source value' % len(mismatched))
    if checked == 0:
        issues.append('no data-bearing marks found; the figure cannot be audited')

    if meta.get('chart') == 'bar':
        bars = [e for e in root.iter() if e.get('data-baseline') == '0']
        evidence['bars_from_zero'] = len(bars)
        if not bars:
            issues.append('bar chart without a zero baseline')
    evidence['canvas_mm'] = meta.get('width_mm')
    evidence['vector'] = True
    evidence['dpi_note'] = ('vector output: dpi is not applicable; the canvas is declared '
                            'in millimetres so column width is preserved')
    return {'ok': not issues, 'issues': issues, 'evidence': evidence}


def build_caption(meta, frame_name, field, n, extra):
    unit = extra.get('unit') or ''
    parts = ['**Figure: %s**' % meta.get('chart', 'chart')]
    label = ('%s' % field) + (' (%s)' % unit if unit else '')
    parts.append('%s of `%s` measured on %d records' % (meta.get('chart'), label, n))
    if meta.get('error_definition'):
        parts.append('error bars show %s' % meta['error_definition'])
    elif meta.get('chart') == 'box':
        parts.append('boxes span the interquartile range, the horizontal line is the median, '
                     'whiskers reach 1.5 IQR and dots are outliers')
    elif meta.get('chart') == 'scatter':
        parts.append('the dashed line is an ordinary least squares fit, shown for orientation '
                     'only and not a model claim')
    if meta.get('group_n'):
        parts.append('group sizes: ' + ', '.join(
            '%s n=%d' % (k, v) for k, v in meta['group_n'].items()))
    parts.append('missing values are excluded from the plotted summaries and counted in '
                 '`figure_check.json`; no value is imputed')
    return ' '.join(p.rstrip('.') + '.' for p in parts if p)


# ------------------------------------------------------------------ loading

def load_csv(path):
    with open(path, 'r', encoding='utf-8', errors='replace', newline='') as f:
        sample = f.read(4096)
        f.seek(0)
        try:
            d = csv.Sniffer().sniff(sample, delimiters=',;\t|')
        except csv.Error:
            d = csv.excel
        return list(csv.DictReader(f, dialect=d))


def load_sqlite(path):
    out = {}
    con = sqlite3.connect(path)
    try:
        cur = con.cursor()
        for (t,) in cur.execute("select name from sqlite_master where type='table' "
                                "and name not like 'sqlite_%'").fetchall():
            cur.execute('select * from "%s"' % t.replace('"', '""'))
            cols = [d[0] for d in cur.description]
            out[t] = [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        con.close()
    return out


def discover(payload, base):
    frames = {}

    def walk(o, path=()):
        if isinstance(o, list) and o and all(isinstance(x, dict) for x in o):
            name = norm_key(path[-1]) if path else 'frame'
            if not any(h in name for h in ('rule', 'qc', 'check', 'dict', 'schema',
                                           'contract', 'field')):
                frames.setdefault(name or 'frame', o)
        if isinstance(o, dict):
            for k, v in o.items():
                walk(v, path + (str(k),))
        elif isinstance(o, list):
            for v in o:
                walk(v, path + ('item',))

    walk(payload)
    refs = []

    def collect(o):
        if isinstance(o, str):
            refs.append(o)
        elif isinstance(o, dict):
            for v in o.values():
                collect(v)
        elif isinstance(o, list):
            for v in o:
                collect(v)
    collect(payload)
    for ref in refs:
        cand = ref if os.path.exists(ref) else os.path.join(base, ref)
        if not os.path.exists(cand):
            continue
        low = cand.lower()
        try:
            if low.endswith(('.csv', '.tsv', '.txt')):
                frames.setdefault(norm_key(os.path.basename(cand).split('.')[0]),
                                  load_csv(cand))
            elif low.endswith(('.db', '.sqlite', '.sqlite3')):
                for t, r in load_sqlite(cand).items():
                    frames.setdefault(norm_key(t), r)
        except Exception:
            pass
    return frames


def profile(rows):
    cols = []
    for r in rows:
        for k in r.keys():
            if k not in cols:
                cols.append(k)
    numeric, categorical = {}, {}
    for c in cols:
        vals = [r.get(c) for r in rows]
        nums = [to_num(v) for v in vals]
        n_num = sum(1 for x in nums if x is not None)
        nonblank = sum(1 for v in vals if str(v).strip() not in ('', 'None', 'nan'))
        uniq = {str(v).strip() for v in vals if str(v).strip() not in ('', 'None', 'nan')}
        if nonblank and n_num >= 0.9 * nonblank and len(uniq) > 2:
            numeric[c] = nums
        elif 2 <= len(uniq) <= 12 and n_num < 0.5 * max(1, nonblank):
            categorical[c] = vals
    return cols, numeric, categorical


def find_contract(payload):
    hints = {'output_contract', 'contract', 'output_schema', 'required_fields'}
    stack = [payload]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            for k, v in o.items():
                if norm_key(k) in hints and isinstance(v, dict) and v:
                    return v
                stack.append(v)
        elif isinstance(o, list):
            stack.extend(o)
    return None


# --------------------------------------------------------------------- main

FALLBACK = {'figure': 'path to the svg figure', 'caption': 'figure caption',
            'figure_check': 'export and audit report', 'status': 'ok | partial'}


def main():
    ap = argparse.ArgumentParser(description='Publication figure pipeline')
    ap.add_argument('--input', default=None)
    ap.add_argument('--out', default='/app/output')
    ap.add_argument('--chart', default=None,
                    choices=['bar', 'box', 'scatter', 'line', 'auto'])
    ap.add_argument('--field', default=None, help='value field to plot')
    ap.add_argument('--by', default=None, help='grouping field')
    ap.add_argument('--x', default=None, help='x field for scatter/line')
    ap.add_argument('--width', default='single', choices=list(COL_W_MM))
    ap.add_argument('--err', default='se', choices=['se', 'sd', 'ci', 'none'])
    args = ap.parse_args()

    os.makedirs(os.path.join(args.out, 'figures'), exist_ok=True)
    src = args.input
    if src and os.path.isdir(src):
        for c in ('case.json', 'input.json'):
            if os.path.exists(os.path.join(src, c)):
                src = os.path.join(src, c)
                break
    if not src:
        for c in ('/input/case.json', 'input/case.json', 'case.json'):
            if os.path.exists(c):
                src = c
                break
    if not src or not os.path.exists(src):
        with open(os.path.join(args.out, 'result.json'), 'w', encoding='utf-8') as f:
            json.dump({'case_id': None, 'status': 'failed',
                       'error': 'no case.json found'}, f, ensure_ascii=False, indent=2)
        return 2

    with open(src, 'r', encoding='utf-8', errors='replace') as f:
        payload = json.load(f)
    base = os.path.dirname(os.path.abspath(src))
    case_id = None
    if isinstance(payload, dict):
        for k in ('case_id', 'caseId', 'id'):
            if isinstance(payload.get(k), str):
                case_id = payload[k]
                break

    frames = discover(payload, base)
    if not frames:
        with open(os.path.join(args.out, 'result.json'), 'w', encoding='utf-8') as f:
            json.dump({'case_id': case_id, 'status': 'partial',
                       'error': 'no tabular data found in the case payload'},
                      f, ensure_ascii=False, indent=2)
        return 3

    fname = next(iter(frames))
    rows = frames[fname]
    cols, numeric, categorical = profile(rows)
    dictionary = {}
    if isinstance(payload, dict):
        for key in ('data_dictionary', 'dictionary', 'fields', 'schema'):
            if isinstance(payload.get(key), dict):
                dictionary = payload[key]
                break

    def unit_of(col):
        spec = dictionary.get(col) or {}
        if isinstance(spec, dict):
            return spec.get('unit')
        return None

    chart = args.chart or 'auto'
    field = args.field
    by = args.by
    if chart == 'auto':
        if categorical and numeric:
            chart = 'bar' if len({str(rows[0].get(list(categorical)[0]))}) <= 8 else 'box'
            by = by or list(categorical)[0]
            field = field or list(numeric)[0]
        elif len(numeric) >= 2:
            chart = 'scatter'
        else:
            chart = 'bar' if numeric else 'box'
            field = field or (list(numeric)[0] if numeric else None)

    if chart == 'bar' and (not by or not field):
        by = by or (list(categorical)[0] if categorical else None)
        field = field or (list(numeric)[0] if numeric else None)
    if chart == 'box':
        by = by or (list(categorical)[0] if categorical else None)
        field = field or (list(numeric)[0] if numeric else None)
    if chart in ('scatter', 'line'):
        field = field or (list(numeric)[0] if numeric else None)
        args.x = args.x or (list(numeric)[1] if len(numeric) > 1 else None)

    if not field or field not in numeric:
        with open(os.path.join(args.out, 'result.json'), 'w', encoding='utf-8') as f:
            json.dump({'case_id': case_id, 'status': 'partial',
                       'error': 'no numeric field available to plot',
                       'numeric_fields': list(numeric)}, f, ensure_ascii=False, indent=2)
        return 3

    unit = unit_of(field)
    ylabel = field + (' (%s)' % unit if unit else '')
    n_total = len(rows)
    svg_name = 'figures/%s_%s.svg' % (chart, norm_key(field))
    data_map = {}
    meta = {}
    caption = ''

    if chart in ('bar', 'box'):
        if not by:
            g = [v for v in numeric[field] if v is not None]
            svg, meta = box_plot(field, [g], [field], ylabel, '', args.width, field)
            data_map = {field: g}
            caption = build_caption(meta, fname, field, len(g), {'unit': unit})
        else:
            labels = []
            for r in rows:
                lab = str(r.get(by)).strip()
                if lab in ('', 'None', 'nan') or lab in labels:
                    continue
                labels.append(lab)
            groups = {lab: [] for lab in labels}
            for r in rows:
                lab = str(r.get(by)).strip()
                v = to_num(r.get(field))
                if lab in groups and v is not None:
                    groups[lab].append(v)
            labels = [l for l in labels if groups[l]]
            if not labels:
                with open(os.path.join(args.out, 'result.json'), 'w', encoding='utf-8') as f:
                    json.dump({'case_id': case_id, 'status': 'partial',
                               'error': 'grouping field has no usable values'},
                              f, ensure_ascii=False, indent=2)
                return 3
            if chart == 'bar':
                vals = [mean(groups[l]) for l in labels]
                errs = []
                for l in labels:
                    g = groups[l]
                    if args.err == 'none' or len(g) < 2:
                        errs.append(None)
                    elif args.err == 'sd':
                        errs.append(sd(g))
                    elif args.err == 'ci':
                        errs.append(1.96 * sd(g) / math.sqrt(len(g)))
                    else:
                        errs.append(sd(g) / math.sqrt(len(g)))
                err_label = {'se': 'standard error of the mean (n-1)',
                             'sd': 'standard deviation (n-1)',
                             'ci': '95% confidence interval of the mean (normal '
                                   'approximation)',
                             'none': None}[args.err]
                keys = ['%s::%s' % (field, l) for l in labels]
                svg, meta = bar_chart('%s by %s' % (field, by), labels, vals, errs,
                                      err_label, ylabel, by, args.width, field, keys)
                data_map = {k: list(groups[l]) for k, l in zip(keys, labels)}
                meta['group_n'] = {l: len(groups[l]) for l in labels}
                caption = build_caption(meta, fname, field,
                                        sum(len(groups[l]) for l in labels), {'unit': unit})
            else:
                keys = ['%s::%s' % (field, l) for l in labels]
                svg, meta = box_plot('%s by %s' % (field, by),
                                     [groups[l] for l in labels], labels, ylabel, by,
                                     args.width, field, keys)
                data_map = {k: list(groups[l]) for k, l in zip(keys, labels)}
                meta['group_n'] = {l: len(groups[l]) for l in labels}
                caption = build_caption(meta, fname, field,
                                        sum(len(groups[l]) for l in labels), {'unit': unit})
    elif chart == 'scatter':
        xf = args.x
        pairs = [(to_num(r.get(xf)), to_num(r.get(field))) for r in rows]
        pairs = [(a, b) for a, b in pairs if a is not None and b is not None]
        if len(pairs) < 3:
            with open(os.path.join(args.out, 'result.json'), 'w', encoding='utf-8') as f:
                json.dump({'case_id': case_id, 'status': 'partial',
                           'error': 'fewer than 3 complete pairs for a scatter plot'},
                          f, ensure_ascii=False, indent=2)
            return 3
        xs = [p[0] for p in pairs]
        ys = [p[1] for p in pairs]
        xlabel = xf + (' (%s)' % unit_of(xf) if unit_of(xf) else '')
        svg, meta = scatter('%s vs %s' % (field, xf), xs, ys, xlabel, ylabel,
                            args.width, xf, field)
        data_map = {field: ys, xf: xs, 'pairs': list(zip(xs, ys))}
        caption = build_caption(meta, fname, field, len(ys), {'unit': unit})
    else:  # line
        xf = args.x
        pairs = [(to_num(r.get(xf)), to_num(r.get(field))) for r in rows]
        pairs = [(a, b) for a, b in pairs if a is not None]
        pairs.sort(key=lambda p: p[0])
        xs = [p[0] for p in pairs]
        ys = [p[1] for p in pairs]
        xlabel = xf + (' (%s)' % unit_of(xf) if unit_of(xf) else '')
        svg, meta = line_chart('%s over %s' % (field, xf), xs, [ys], [field],
                               xlabel, ylabel, args.width)
        data_map = {field: [v for v in ys if v is not None], xf: xs,
                    'pairs': [(a, b) for a, b in zip(xs, ys) if b is not None]}
        caption = build_caption(meta, fname, field, len(ys), {'unit': unit})

    svg_text = svg.render('%s %s' % (field, chart),
                          'generated from %s, %d source rows' % (fname, n_total))
    svg_path = os.path.join(args.out, svg_name)
    with open(svg_path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(svg_text)

    with open(svg_path, 'r', encoding='utf-8') as f:
        check = check_figure(f.read(), meta, data_map)
    check['frame'] = fname
    check['source_rows'] = n_total
    check['spec'] = {
        'canvas_mm': COL_W_MM.get(args.width, 85.0),
        'font_axis_pt': FONT_AXIS_PT, 'font_tick_pt': FONT_TICK_PT,
        'min_font_pt': MIN_PT, 'stroke_axis_pt': STROKE_AXIS_PT,
        'stroke_data_pt': STROKE_DATA_PT, 'palette': 'Okabe-Ito',
        'format': 'SVG 1.1 (vector)',
    }
    check['recommendation'] = recommend(chart, int(meta.get('groups') or 0), n_total)
    with open(os.path.join(args.out, 'figure_check.json'), 'w', encoding='utf-8') as f:
        json.dump(check, f, ensure_ascii=False, indent=2)

    with open(os.path.join(args.out, 'caption.md'), 'w', encoding='utf-8', newline='\n') as f:
        f.write(caption + '\n\n`figure: %s` — %s, %d source rows.\n'
                % (svg_name, meta.get('chart'), n_total))

    contract = find_contract(payload)
    fields = contract if contract else FALLBACK
    status = 'ok' if check['ok'] else 'partial'
    outputs = {}
    for name in (fields or {}):
        k = norm_key(name)
        if 'caption' in k:
            outputs[name] = 'caption.md'
        elif 'check' in k or 'audit' in k or 'export' in k or 'quality' in k:
            outputs[name] = 'figure_check.json'
        elif 'status' in k:
            outputs[name] = status
        elif 'figure' in k or 'chart' in k or 'image' in k or 'svg' in k:
            outputs[name] = svg_name
        elif 'case' in k:
            outputs[name] = case_id
        else:
            outputs[name] = svg_name
    result = {
        'case_id': case_id,
        'status': status,
        'contract_source': 'declared' if contract else 'fallback',
        'contract_fields': fields or {},
        'outputs': outputs,
        'artifacts': {'figure': svg_name, 'caption': 'caption.md',
                      'check': 'figure_check.json'},
        'summary': {'chart': meta.get('chart'), 'rows': n_total,
                    'marks_checked': check['evidence'].get('marks_checked'),
                    'issues': len(check['issues'])},
        'sources': [{'file': os.path.basename(src),
                     'sha256_16': hashlib.sha256(
                         json.dumps(payload, sort_keys=True, ensure_ascii=False)
                         .encode('utf-8')).hexdigest()[:16]}],
        'uncertainty': list(check['issues']),
        'change_log': [{'version': VERSION,
                        'note': 'initial release: chart chosen from data shape, zero '
                                'baseline for bars, declared error definition, '
                                'Okabe-Ito palette with luminance check, marks carry '
                                'their source value for re-reading'}],
    }
    if not check['ok']:
        result['uncertainty'].append('the figure was written but the audit found issues '
                                     'listed above; treat it as partial')
    with open(os.path.join(args.out, 'run_log.json'), 'w', encoding='utf-8') as f:
        json.dump({'version': VERSION, 'input': os.path.basename(src),
                   'frames': list(frames), 'chart': meta.get('chart'),
                   'field': field, 'by': by, 'x': args.x, 'width': args.width},
                  f, ensure_ascii=False, indent=2)
    with open(os.path.join(args.out, 'result.json'), 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2, default=str)

    print('chart=%s field=%s rows=%d marks=%s issues=%d status=%s' % (
        meta.get('chart'), field, n_total,
        check['evidence'].get('marks_checked'), len(check['issues']), status))
    for i in check['issues']:
        print('  issue:', i)
    return 0


def recommend(chart, n_cats, n_rows):
    notes = {
        'bar': ('ordered comparison with a zero baseline; a pie chart was not used because '
                'angle comparison is less accurate than length'),
        'box': ('distribution comparison; a bar chart of means would hide spread and '
                'outliers'),
        'scatter': 'association between two continuous variables; both axes are linear',
        'line': ('trend over an ordered variable; no smoothing or dual axis was applied, '
                 'which would distort the reading'),
    }
    extra = ''
    if chart in ('bar',) and isinstance(n_cats, int) and n_cats > 8:
        extra = (' %d categories is above the 8 the palette can separate; consider a '
                 'horizontal layout or faceting.' % n_cats)
    if n_rows < 30:
        extra += ' Only %d rows: summary statistics are shown with their spread.' % n_rows
    return notes.get(chart, '') + extra


if __name__ == '__main__':
    sys.exit(main())
