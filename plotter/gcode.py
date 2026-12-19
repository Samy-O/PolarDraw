"""Turn page strokes into a plot on a Makelangelo-style polargraph: placement on the board, stroke order,
G-code and estimates. Pure: no files, no serial port.

Two coordinate systems:
  board    the app's own: mm from the bottom-left corner of the drawing area, X to the right, Y up.
           The preview, placement and the page corner use it.
  machine  the firmware's: the origin in the middle of the drawing area, X to the right, Y up, as the
           Makelangelo software and its Marlin firmware use. Only G-code is written in it.
"""
import math
import re
from dataclasses import asdict, dataclass, field

PEN_UP = "M280 P0 S{pen_up_angle} T{pen_up_ms} ; pen up"
PEN_DOWN = "M280 P0 S{pen_down_angle} T{pen_down_ms} ; pen down"

DEFAULT_HEADER = """; PolarDraw
G21 ; millimetres
G90 ; absolute coordinates
M280 P0 S{pen_up_angle} T{pen_up_ms} ; pen up before anything moves
G28 X Y ; find home
M201 X{accel} Y{accel} ; acceleration for this plot only (not saved)
M204 S{accel}
"""

# No M18 at the end: with the motors off, a polargraph's gondola drops.
DEFAULT_FOOTER = """M280 P0 S{pen_up_angle} T{pen_up_ms} ; pen up
M400 ; wait for the moves to finish
"""

# A pause for another pen. Marlin shows the message on the LCD and waits for its button, or for Continue in the app.
PEN_CHANGE = "M0 {message}"


@dataclass
class Settings:
    board_w: float = 1336.0      # drawing area: the Makelangelo Huge's limits, centred on the machine's origin
    board_h: float = 2000.0
    scale: float = 100.0         # percent
    stretch: float = 100.0       # height on the board, in percent of what the scale alone gives: 100 keeps proportions
    rotate: bool = False         # turn the page 90 degrees clockwise
    center: bool = True          # centre the page on the board
    origin_x: float = 0.0        # else: board position of the page's bottom-left corner
    origin_y: float = 0.0
    fit_margin: float = 20.0     # margin kept by "Fit to board"
    top_clearance: float = 250.0  # band under the motors kept clear: the belts are nearly flat there, the pen wanders
    pen_up_angle: float = 90.0   # servo angles, degrees
    pen_down_angle: float = 25.0
    pen_up_ms: float = 150.0     # how long the servo takes to move: the firmware waits this long
    pen_down_ms: float = 250.0
    draw_speed: float = 50.0     # mm/s
    travel_speed: float = 50.0   # mm/s
    accel: float = 100.0         # mm/s²
    optimize: bool = True
    pen_change: bool = False     # draw one layer at a time, pausing for a pen change before each
    min_seg: float = 0.3         # drop points closer than this to the previous one
    header: str = DEFAULT_HEADER
    footer: str = DEFAULT_FOOTER
    pen_up_gcode: str = PEN_UP
    pen_down_gcode: str = PEN_DOWN

    @classmethod
    def from_dict(cls, d):
        known = {k: v for k, v in (d or {}).items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def to_dict(self):
        return asdict(self)


@dataclass
class Plan:
    strokes: list               # pen positions on the board, in drawing order
    travels: list               # pen-up moves, ((x0, y0), (x1, y1))
    page: tuple                 # page rectangle on the board: (x, y, w, h)
    gcode: str
    times: list = field(default_factory=list)  # per G-code line: estimated seconds from the start once it is done
    draw_len: float = 0.0
    travel_len: float = 0.0
    lifts: int = 0
    seconds: float = 0.0
    out_of_bounds: bool = False
    pen_min: tuple = (0.0, 0.0)  # board coordinates
    pen_max: tuple = (0.0, 0.0)
    notes: list = field(default_factory=list)
    bounds_message: str = ""     # what is out of bounds, by how much, and what to do
    top_message: str = ""        # how far the drawing goes into the band under the motors


# ---------- coordinates ----------
def to_machine(x, y, s):
    return x - s.board_w / 2, y - s.board_h / 2


def to_board(x, y, s):
    return x + s.board_w / 2, y + s.board_h / 2


# ---------- placement ----------
def placed_page_size(page_w, page_h, s):
    w, h = (page_h, page_w) if s.rotate else (page_w, page_h)
    k = s.scale / 100.0
    return w * k, h * k * s.stretch / 100.0


BOUNDS_TOL = 0.01  # mm past the edge that still counts as on it: positions are rounded to this


def usable(s):
    """The part of the board Centre and Fit use: (x, y, w, h), all but the band under the motors."""
    top = min(max(s.top_clearance, 0.0), s.board_h * 0.9)
    return 0.0, 0.0, s.board_w, s.board_h - top


def fit_scale(page_w, page_h, s):
    """Largest scale, in percent, that fits the page on the board inside the fit margin."""
    w, h = placed_page_size(page_w, page_h, Settings(rotate=s.rotate, scale=100.0, stretch=s.stretch))
    if w <= 0 or h <= 0:
        return 100.0
    _, _, area_w, area_h = usable(s)
    avail_w, avail_h = area_w - 2 * s.fit_margin, area_h - 2 * s.fit_margin
    return max(1.0, math.floor(min(avail_w / w, avail_h / h) * 1000) / 10)


def place(strokes, page_w, page_h, s):
    """Page coordinates (mm, y down) -> board coordinates (mm, y up, origin bottom-left)."""
    k = s.scale / 100.0
    ky = k * s.stretch / 100.0   # along the board's Y
    w, h = placed_page_size(page_w, page_h, s)
    if s.center:
        ax, ay, aw, ah = usable(s)
        ox, oy = ax + (aw - w) / 2, ay + (ah - h) / 2
    else:
        ox, oy = s.origin_x, s.origin_y
    out = []
    for st in strokes:
        if s.rotate:  # clockwise as seen on the page: (x, y) -> (page_h - y, x)
            pts = [((page_h - y) * k + ox, h - x * ky + oy) for x, y in st]
        else:
            pts = [(x * k + ox, h - y * ky + oy) for x, y in st]
        out.append(pts)
    return out, (ox, oy, w, h)


def simplify(stroke, min_seg):
    if len(stroke) < 2:
        return stroke
    out = [stroke[0]]
    for p in stroke[1:-1]:
        if math.dist(p, out[-1]) >= min_seg:
            out.append(p)
    if math.dist(stroke[-1], out[-1]) > 1e-9 or len(out) == 1:
        out.append(stroke[-1])
    return out


def convex_hull(points):
    """The convex hull of points, counter-clockwise from the lowest-left one, without repeating it (Andrew's
    monotone chain)."""
    pts = sorted(set(points))
    if len(pts) < 3:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def order_strokes(strokes, start=(0.0, 0.0)):
    """Greedy nearest neighbour on stroke ends, reversing a stroke when its far end is closer."""
    n = len(strokes)
    if n < 2:
        return list(strokes)
    xs = [p[0] for s in strokes for p in (s[0], s[-1])]
    ys = [p[1] for s in strokes for p in (s[0], s[-1])]
    extent = max(max(xs) - min(xs), max(ys) - min(ys), 1e-6)
    cell = max(extent / math.sqrt(n), 1e-3)
    grid = {}
    for i, s in enumerate(strokes):
        for rev, p in ((False, s[0]), (True, s[-1])):
            grid.setdefault((int(p[0] // cell), int(p[1] // cell)), []).append((p, i, rev))
    used = [False] * n
    out, cur = [], start
    max_ring = int(extent / cell) + 2
    for _ in range(n):
        cx, cy = int(cur[0] // cell), int(cur[1] // cell)
        best = None
        r = 0
        while r <= max_ring + abs(cx) + abs(cy):
            for gx in range(cx - r, cx + r + 1):
                for gy in (range(cy - r, cy + r + 1) if gx in (cx - r, cx + r) else (cy - r, cy + r)):
                    bucket = grid.get((gx, gy))
                    if not bucket:
                        continue
                    keep = []
                    for e in bucket:
                        if used[e[1]]:
                            continue
                        keep.append(e)
                        d = math.dist(cur, e[0])
                        if best is None or d < best[0]:
                            best = (d, e[1], e[2])
                    grid[(gx, gy)] = keep
            # everything in ring r+1 or further is at least r*cell away
            if best is not None and best[0] <= r * cell:
                break
            r += 1
        if best is None:
            break
        _, i, rev = best
        used[i] = True
        s = strokes[i][::-1] if rev else strokes[i]
        out.append(s)
        cur = s[-1]
    return out


# ---------- templates ----------
def _fmt(v):
    s = f"{v:.3f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def fill_template(text, values):
    return re.sub(r"\{(\w+)\}", lambda m: _fmt(values[m.group(1)]) if m.group(1) in values else m.group(0), text)


def template_values(s):
    return {"pen_up_angle": s.pen_up_angle, "pen_down_angle": s.pen_down_angle, "pen_up_ms": s.pen_up_ms,
            "pen_down_ms": s.pen_down_ms, "travel_feed": s.travel_speed * 60, "draw_feed": s.draw_speed * 60,
            "accel": s.accel, "board_w": s.board_w, "board_h": s.board_h,
            "left": -s.board_w / 2, "right": s.board_w / 2, "bottom": -s.board_h / 2, "top": s.board_h / 2}


def pen_up(s):
    return fill_template(s.pen_up_gcode, template_values(s)).strip()


def pen_down(s):
    return fill_template(s.pen_down_gcode, template_values(s)).strip()


def _lines(text):
    return [line for line in text.rstrip("\n").split("\n")] if text.strip() else []


# ---------- the plan ----------
def build_plan(layers, page_w, page_h, s, header=True, footer=True):
    """layers: [(name, strokes in page coordinates)], in order. Returns a Plan with its G-code.
    Without pen changes, all layers are drawn as one, ordered together. header, footer: whether its G-code has
    them (one drawing of several has the header only if it is the first, the footer only if the last)."""
    groups = []
    page = None
    if s.pen_change and len(layers) > 1:
        for name, strokes in layers:
            placed, page = place(strokes, page_w, page_h, s)
            groups.append((name, placed))
    else:
        placed, page = place([st for _, sts in layers for st in sts], page_w, page_h, s)
        groups.append((None, placed))
    if page is None:
        _, page = place([], page_w, page_h, s)

    tv = template_values(s)
    tf, df = _fmt(tv["travel_feed"]), _fmt(tv["draw_feed"])
    up, down = pen_up(s), pen_down(s)
    ds, ts = max(s.draw_speed, 1e-6), max(s.travel_speed, 1e-6)
    t_up, t_down = max(s.pen_up_ms, 0) / 1000, max(s.pen_down_ms, 0) / 1000

    body = []    # (G-code line, estimated seconds from the start of the drawing once it is done)
    strokes_out, travels, draw_len, travel_len, lifts = [], [], 0.0, 0.0, 0
    lo = [math.inf, math.inf]
    hi = [-math.inf, -math.inf]
    t = 0.0
    last_xy = None
    cur = (page[0], page[1])  # start ordering from the page corner

    def xy(p):
        lo[0], lo[1] = min(lo[0], p[0]), min(lo[1], p[1])
        hi[0], hi[1] = max(hi[0], p[0]), max(hi[1], p[1])
        mx, my = to_machine(p[0], p[1], s)
        return f"X{_fmt(mx)} Y{_fmt(my)}"

    for name, placed in groups:
        placed = [simplify(st, s.min_seg) for st in placed]
        placed = [st for st in placed if len(st) >= 2]
        if not placed:
            continue
        if s.optimize:
            placed = order_strokes(placed, start=cur)
        if name is not None:
            msg = re.sub(r"[;\r\n]", " ", f"Pen for layer {name}, then continue").strip()
            body.append((PEN_CHANGE.format(message=msg), t))
        pen = None  # last pen position while down
        for st in placed:
            if pen is None or math.dist(pen, st[0]) > 1e-3:
                if pen is not None:
                    t += t_up
                    body.append((up, t))
                if last_xy is not None:
                    travels.append((last_xy, st[0]))
                    d = math.dist(last_xy, st[0])
                    travel_len += d
                    t += d / ts
                body.append((f"G0 {xy(st[0])} F{tf}", t))
                t += t_down
                body.append((down, t))
                lifts += 1
                first = True
            else:
                first = False
            prev = st[0]
            for p in st[1:]:
                d = math.dist(prev, p)
                draw_len += d
                t += d / ds
                body.append((f"G1 {xy(p)}" + (f" F{df}" if first else ""), t))
                first = False
                prev = p
            pen = last_xy = cur = st[-1]
            strokes_out.append(st)
        if pen is not None:
            t += t_up
            body.append((up, t))

    seconds = t
    head = _lines(fill_template(s.header, tv)) if header else []
    foot = _lines(fill_template(s.footer, tv)) if footer else []
    lines = head + ["; ---- drawing ----"] + [b[0] for b in body] + foot
    times = [0.0] * len(head) + [0.0] + [b[1] for b in body] + [seconds] * len(foot)
    gcode = "\n".join(lines) + "\n"
    has = lo[0] != math.inf
    message = bounds_message(lo, hi, s) if has else ""
    plan = Plan(strokes_out, travels, page, gcode, times, draw_len, travel_len, lifts, seconds, bool(message),
                tuple(lo) if has else (0.0, 0.0), tuple(hi) if has else (0.0, 0.0))
    if has:
        plan.top_message = top_message(hi[1], s)
        if plan.top_message:
            plan.notes.append(plan.top_message)
    if message:
        plan.bounds_message = message
        plan.notes.append(message)
    if not strokes_out:
        plan.notes.append("Nothing to draw: no visible stroked shapes in the selected layers.")
    return plan


def join_plans(plans, names, selected=0):
    """Several drawings plotted one after the other, as one plan. Between two, the plot pauses (M0) for the
    next one, as for a pen change: the plotter's button, or Continue in the app, goes on. Each plan was built
    with build_plan, the first with the header only, the last with the footer only. The page is the selected
    drawing's."""
    if len(plans) == 1:
        return plans[0]
    lines, times = [], []
    t = 0.0
    for i, p in enumerate(plans):
        if i:
            msg = re.sub(r"[;*\r\n]", " ", f"Done {names[i - 1]}. Next {names[i]}, then continue").strip()
            lines.append(PEN_CHANGE.format(message=msg))
            times.append(t)
        lines += p.gcode.rstrip("\n").split("\n")
        times += [t + x for x in p.times]
        t += p.seconds
    drawn = [p for p in plans if p.strokes]
    plan = Plan([st for p in plans for st in p.strokes], [tr for p in plans for tr in p.travels],
                plans[selected].page, "\n".join(lines) + "\n", times, sum(p.draw_len for p in plans),
                sum(p.travel_len for p in plans), sum(p.lifts for p in plans), t,
                any(p.out_of_bounds for p in plans),
                (min(p.pen_min[0] for p in drawn), min(p.pen_min[1] for p in drawn)) if drawn else (0.0, 0.0),
                (max(p.pen_max[0] for p in drawn), max(p.pen_max[1] for p in drawn)) if drawn else (0.0, 0.0))
    plan.bounds_message = " ".join(f"{n}: {p.bounds_message}" for n, p in zip(names, plans) if p.bounds_message)
    plan.top_message = " ".join(f"{n}: {p.top_message}" for n, p in zip(names, plans) if p.top_message)
    return plan


def top_message(top_y, s):
    """A warning when the pen goes into the band under the motors. Not a refusal: the firmware can try."""
    _, _, _, ah = usable(s)
    into = top_y - ah
    if into <= BOUNDS_TOL or s.top_clearance <= 0:
        return ""
    return (f"The drawing goes {math.ceil(into):g} mm into the {s.top_clearance:g} mm band under the motors, where "
            "the belts are nearly flat and the pen cannot hold a line. Move it down, or lower the scale.")


def bounds_message(lo, hi, s, what="drawing"):
    """Why the pen cannot go from lo to hi (board coordinates), and what to do about it. Empty when it stays
    on the board."""
    def mm(v):
        return f"{math.ceil(v * 10 - 1e-6) / 10:g} mm"

    sides = [("left", -lo[0], "to the right"), ("right", hi[0] - s.board_w, "to the left"),
             ("bottom", -lo[1], "up"), ("top", hi[1] - s.board_h, "down")]
    out = [x for x in sides if x[1] > BOUNDS_TOL]
    if not out:
        return ""
    where = " and ".join(f"{mm(d)} past the {side} edge" for side, d, _ in out)
    why = f"The {what} goes {where} of the board. "
    if hi[0] - lo[0] > s.board_w + BOUNDS_TOL or hi[1] - lo[1] > s.board_h + BOUNDS_TOL:
        return why + "It is too large: lower the scale, or use Fit to board."
    return why + "Move it " + " and ".join(f"{mm(d)} {move}" for _, d, move in out) + "."


# ---------- existing G-code ----------
_MOVE = re.compile(r"^\s*(?:N\d+\s+)?G0?([01])\b([^;*]*)", re.I)
_ARG = re.compile(r"([XYZ])\s*([-+]?\d*\.?\d+)", re.I)
_SERVO = re.compile(r"^\s*(?:N\d+\s+)?M280\b[^;]*?\bS\s*([-+]?\d*\.?\d+)", re.I)


def _code(raw):
    return raw.split(";", 1)[0].split("*", 1)[0].strip().upper()


def preview_gcode(text, s):
    """Strokes and travels from existing G-code in machine coordinates, returned in board coordinates.
    The pen is down after an M280 whose angle is nearer the pen-down angle than the pen-up angle. A file
    with no M280 at all counts G1 as drawing and G0 as travel."""
    servo = any(_SERVO.match(line) for line in text.splitlines())
    x = y = 0.0
    down = False
    strokes, travels, cur = [], [], None
    absolute = True
    for raw in text.splitlines():
        line = _code(raw)
        if not line:
            continue
        if re.match(r"^(N\d+\s+)?G91\b", line):
            absolute = False
        elif re.match(r"^(N\d+\s+)?G90\b", line):
            absolute = True
        m = _SERVO.match(line)
        if m:
            a = float(m.group(1))
            down = abs(a - s.pen_down_angle) < abs(a - s.pen_up_angle)
            if not down:
                cur = None
            continue
        m = _MOVE.match(line)
        if not m:
            continue
        args = {k.upper(): float(v) for k, v in _ARG.findall(m.group(2))}
        if absolute:
            nx, ny = args.get("X", x), args.get("Y", y)
        else:
            nx, ny = x + args.get("X", 0.0), y + args.get("Y", 0.0)
        drawing = down if servo else m.group(1) == "1"
        if (nx, ny) != (x, y):
            a, b = to_board(x, y, s), to_board(nx, ny, s)
            if drawing:
                if cur is None:
                    cur = [a]
                    strokes.append(cur)
                cur.append(b)
            else:
                travels.append((a, b))
                cur = None
        if not drawing:
            cur = None
        x, y = nx, ny
    return strokes, travels


def out_of_board(text, s):
    """Moves in existing G-code that leave the board: a list of (line number, x, y) in machine coordinates,
    first line 1. Follows G90/G91; relative moves before any absolute position count from the origin."""
    x = y = 0.0
    absolute = True
    out = []
    hw, hh = s.board_w / 2 + BOUNDS_TOL, s.board_h / 2 + BOUNDS_TOL
    for n, raw in enumerate(text.splitlines(), 1):
        line = _code(raw)
        if not line:
            continue
        if re.match(r"^(N\d+\s+)?G91\b", line):
            absolute = False
        elif re.match(r"^(N\d+\s+)?G90\b", line):
            absolute = True
        elif re.match(r"^(N\d+\s+)?G28\b", line):
            x = y = 0.0
        m = _MOVE.match(line)
        if not m:
            continue
        args = {k.upper(): float(v) for k, v in _ARG.findall(m.group(2))}
        if absolute:
            x, y = args.get("X", x), args.get("Y", y)
        else:
            x, y = x + args.get("X", 0.0), y + args.get("Y", 0.0)
        if abs(x) > hw or abs(y) > hh:
            out.append((n, round(x, 2), round(y, 2)))
    return out


def out_of_board_message(bad, s):
    n, x, y = bad[0]
    more = f" and {len(bad) - 1} more" if len(bad) > 1 else ""
    return (f"The G-code moves off the board at line {n}{more}: X{x:g} Y{y:g}, outside the "
            f"{s.board_w:g} × {s.board_h:g} mm drawing area (X ±{s.board_w / 2:g}, Y ±{s.board_h / 2:g}).")
