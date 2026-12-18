"""Load an SVG as polylines in millimetres, grouped by layer. Pure: no GUI, no network.

Coordinates stay in page orientation: origin at the top-left corner of the page, y pointing down.
Curves and arcs are flattened to short line segments.
"""
from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from svgelements import Arc, Close, CubicBezier, Line, Matrix, Move, Path, QuadraticBezier

INK = "{http://www.inkscape.org/namespaces/inkscape}"
UNIT_MM = {"mm": 1.0, "cm": 10.0, "q": 0.25, "in": 25.4, "pt": 25.4 / 72, "pc": 25.4 / 6, "px": 25.4 / 96, "": 25.4 / 96}
SKIP_TAGS = {"defs", "clipPath", "mask", "symbol", "marker", "pattern", "title", "desc", "metadata", "style", "script"}
WARN_TAGS = {"text": "text", "image": "image", "use": "<use> clone"}
SEG_MM = 0.25  # target length of the segments that replace curves


@dataclass
class Layer:
    key: str
    name: str
    color: str | None = None
    strokes: list = field(default_factory=list)  # each stroke: list of (x, y) in mm


@dataclass
class Drawing:
    width: float  # page size in mm
    height: float
    layers: list
    fill_only: int = 0  # shapes skipped because they have a fill but no stroke
    warnings: list = field(default_factory=list)


def parse_length(s):
    """'210mm' -> 210.0, '96' -> 25.4 (px). None for missing, percent or unknown units."""
    if s is None:
        return None
    m = re.fullmatch(r"\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)\s*([a-z%]*)\s*", s, re.I)
    if not m or m.group(2).lower() not in UNIT_MM:
        return None
    return float(m.group(1)) * UNIT_MM[m.group(2).lower()]


def _local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _style(el):
    """Presentation attributes, overridden by the style attribute."""
    props = {k: el.get(k) for k in ("stroke", "fill", "display", "visibility") if el.get(k) is not None}
    for decl in (el.get("style") or "").split(";"):
        if ":" in decl:
            k, v = decl.split(":", 1)
            props[k.strip()] = v.strip()
    return props


def _matrix(el):
    t = el.get("transform")
    if not t:
        return None
    m = Matrix(t)
    return (m.a, m.b, m.c, m.d, m.e, m.f)


def _compose(outer, inner):
    """Affine of applying inner first, then outer. Both as (a, b, c, d, e, f)."""
    a1, b1, c1, d1, e1, f1 = outer
    a2, b2, c2, d2, e2, f2 = inner
    return (a1 * a2 + c1 * b2, b1 * a2 + d1 * b2, a1 * c2 + c1 * d2, b1 * c2 + d1 * d2,
            a1 * e2 + c1 * f2 + e1, b1 * e2 + d1 * f2 + f1)


def _apply(m, x, y):
    return (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])


def _num(el, name, default=0.0):
    v = el.get(name)
    try:
        return float(re.match(r"\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)", v).group(1)) if v else default
    except (AttributeError, ValueError):
        return default


def _shape_d(el, tag):
    """Path data for a basic shape, or None."""
    if tag == "path":
        return el.get("d")
    if tag == "rect":
        x, y, w, h = _num(el, "x"), _num(el, "y"), _num(el, "width"), _num(el, "height")
        if w <= 0 or h <= 0:
            return None
        rx, ry = el.get("rx"), el.get("ry")
        rx = _num(el, "rx") if rx is not None else (_num(el, "ry") if ry is not None else 0.0)
        ry = _num(el, "ry") if ry is not None else rx
        rx, ry = min(rx, w / 2), min(ry, h / 2)
        if rx <= 0 or ry <= 0:
            return f"M{x},{y} H{x + w} V{y + h} H{x} Z"
        return (f"M{x + rx},{y} H{x + w - rx} A{rx},{ry} 0 0 1 {x + w},{y + ry} V{y + h - ry} "
                f"A{rx},{ry} 0 0 1 {x + w - rx},{y + h} H{x + rx} A{rx},{ry} 0 0 1 {x},{y + h - ry} "
                f"V{y + ry} A{rx},{ry} 0 0 1 {x + rx},{y} Z")
    if tag in ("circle", "ellipse"):
        cx, cy = _num(el, "cx"), _num(el, "cy")
        rx = _num(el, "r") if tag == "circle" else _num(el, "rx")
        ry = _num(el, "r") if tag == "circle" else _num(el, "ry")
        if rx <= 0 or ry <= 0:
            return None
        return f"M{cx + rx},{cy} A{rx},{ry} 0 1 1 {cx - rx},{cy} A{rx},{ry} 0 1 1 {cx + rx},{cy} Z"
    if tag == "line":
        return f"M{_num(el, 'x1')},{_num(el, 'y1')} L{_num(el, 'x2')},{_num(el, 'y2')}"
    if tag in ("polyline", "polygon"):
        nums = re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?", el.get("points") or "", re.I)
        pts = [f"{nums[i]},{nums[i + 1]}" for i in range(0, len(nums) - 1, 2)]
        if len(pts) < 2:
            return None
        return "M" + " L".join(pts) + (" Z" if tag == "polygon" else "")
    return None


def _flatten(d, m):
    """Path data + affine -> list of strokes in mm."""
    strokes, cur = [], []

    def flush():
        nonlocal cur
        if len(cur) >= 2:
            strokes.append(cur)
        cur = []

    for seg in Path(d):
        if isinstance(seg, Move):
            flush()
            cur = [_apply(m, seg.end.x, seg.end.y)]
            continue
        if seg.start is None or seg.end is None:
            continue
        if not cur:
            cur = [_apply(m, seg.start.x, seg.start.y)]
        if isinstance(seg, (Line, Close)):
            cur.append(_apply(m, seg.end.x, seg.end.y))
            continue
        if isinstance(seg, (CubicBezier, QuadraticBezier)):
            ctrl = [seg.start] + ([seg.control1, seg.control2] if isinstance(seg, CubicBezier) else [seg.control]) + [seg.end]
            pts = [_apply(m, p.x, p.y) for p in ctrl]
        elif isinstance(seg, Arc):
            pts = [_apply(m, p.x, p.y) for p in (seg.point(i / 8) for i in range(9))]
        else:
            continue
        est = sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
        n = max(2, min(2000, math.ceil(est / SEG_MM)))
        for i in range(1, n + 1):
            p = seg.point(i / n)
            cur.append(_apply(m, p.x, p.y))
    flush()
    return strokes


def _root_transform(root):
    """Page size in mm and the user-units -> mm affine, from width, height and viewBox."""
    w, h = parse_length(root.get("width")), parse_length(root.get("height"))
    vb = root.get("viewBox")
    vb = [float(v) for v in re.split(r"[\s,]+", vb.strip())] if vb else None
    if vb and len(vb) == 4 and vb[2] > 0 and vb[3] > 0:
        minx, miny, vw, vh = vb
        if w is None and h is None:
            w, h = vw * UNIT_MM["px"], vh * UNIT_MM["px"]
        elif w is None:
            w = h * vw / vh
        elif h is None:
            h = w * vh / vw
        sx, sy = w / vw, h / vh
        par = (root.get("preserveAspectRatio") or "xMidYMid meet").split()
        if par[0] != "none":
            s = min(sx, sy) if (len(par) < 2 or par[1] == "meet") else max(sx, sy)
            ax, ay = par[0][1:4], par[0][5:8]
            ox = {"Min": 0, "Mid": (w - vw * s) / 2, "Max": w - vw * s}.get(ax, 0)
            oy = {"Min": 0, "Mid": (h - vh * s) / 2, "Max": h - vh * s}.get(ay, 0)
            return w, h, (s, 0, 0, s, ox - minx * s, oy - miny * s)
        return w, h, (sx, 0, 0, sy, -minx * sx, -miny * sy)
    px = UNIT_MM["px"]
    return w, h, (px, 0, 0, px, 0, 0)


def load_svg(source):
    """source: a file path or the SVG text. Returns a Drawing."""
    if isinstance(source, str) and source.lstrip().startswith("<"):
        root = ET.fromstring(source)
    else:
        root = ET.parse(source).getroot()
    w, h, base = _root_transform(root)
    layers, order = {}, []
    counts = {"fill_only": 0}
    skipped = {}

    def layer_for(key, name):
        if key not in layers:
            layers[key] = Layer(key, name)
            order.append(key)
        return layers[key]

    def walk(el, m, inherited, layer):
        tag = _local(el.tag)
        if tag in SKIP_TAGS:
            return
        props = _style(el)
        if props.get("display") == "none":
            return
        style = {**inherited, **{k: v for k, v in props.items() if k != "display"}}
        local = _matrix(el)
        if local:
            m = _compose(m, local)
        if tag == "g" and el.get(INK + "groupmode") == "layer":
            n = len(order) + 1
            layer = (el.get("id") or f"layer{n}", el.get(INK + "label") or el.get("id") or f"Layer {n}")
        if tag in WARN_TAGS:
            skipped[WARN_TAGS[tag]] = skipped.get(WARN_TAGS[tag], 0) + 1
            return
        d = _shape_d(el, tag)
        if d and style.get("visibility") not in ("hidden", "collapse"):
            stroke = style.get("stroke", "none")
            fill = style.get("fill", "black")
            has_stroke = stroke not in ("none", "transparent", "")
            if not has_stroke and fill in ("none", "transparent", ""):
                return
            strokes = _flatten(d, m)
            if strokes:
                L = layer_for(*(layer or ("_root", "(no layer)")))
                if has_stroke:
                    L.strokes.extend(strokes)
                    if L.color is None and stroke.startswith("#"):
                        L.color = stroke
                else:
                    counts["fill_only"] += 1
                    L.strokes.extend(("fill", s) for s in strokes)
        for child in el:
            walk(child, m, style, layer)

    walk(root, base, {}, None)
    if w is None or h is None:  # no page size: use the drawing's extent
        pts = [p for L in layers.values() for s in L.strokes for p in (s[1] if isinstance(s, tuple) else s)]
        w = max((p[0] for p in pts), default=0)
        h = max((p[1] for p in pts), default=0)
    warnings = [f"{n} {what} element{'s' if n > 1 else ''} ignored (convert to paths to plot)" for what, n in skipped.items()]
    return Drawing(w, h, [layers[k] for k in order], counts["fill_only"], warnings)


def strokes_of(layer, include_fill_only):
    """The layer's strokes; fill-only shapes are tagged ('fill', stroke) in Layer.strokes."""
    out = []
    for s in layer.strokes:
        if isinstance(s, tuple):
            if include_fill_only:
                out.append(s[1])
        else:
            out.append(s)
    return out
