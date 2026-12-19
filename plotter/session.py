"""The app's logic behind the window: files, settings, plan, plotter. No GUI code.

Every public method is called from the page (ui/app.js) and returns plain JSON-able data.
Events for the page (log lines, plotter status, prompts) go through emit(dict).
"""
import json
import os
import re
import sys
import threading
from pathlib import Path

from .gcode import (Settings, bounds_message, build_plan, convex_hull, fit_scale, out_of_board, out_of_board_message, pen_down,
                    pen_up, preview_gcode, simplify, to_board, to_machine, usable)
from .marlin import BAUD, Job, Marlin, list_ports
from .svgload import load_svg, strokes_of


def config_dir(name="PolarDraw"):
    """Where settings live: each system's usual place for them."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / name


CONFIG_DIR = config_dir()
OVERFLOW_TOL = 1.0  # mm a drawing may reach past its page before it is placed by its own outline
PREVIEW_STEP = 0.5  # mm: preview lines drop detail finer than this
MAX_TRAVELS = 20000
CONN_DEFAULTS = {"port": "", "baud": str(BAUD), "name": "plot"}
JOG_STEPS = (1, 10, 100)
BUSY = ("running", "pausing", "paused", "stopping")


def _flat(points):
    return [round(v, 2) for p in points for v in p]


class Session:
    def __init__(self, emit, dialogs=None, config_file=None, opener=None):
        self.emit = emit
        self.dialogs = dialogs  # save_file(name) -> path | None
        self.opener = opener    # for tests: (port, baud) -> a serial-like object
        self.config_file = Path(config_file) if config_file else CONFIG_DIR / "settings.json"
        cfg = self._read_config()
        self.s = Settings.from_dict(cfg.get("plot"))
        self.conn = {**CONN_DEFAULTS, **cfg.get("plotter", {})}
        self.ui = cfg.get("ui", {})
        self.drawing = None
        self.raw_gcode = None
        self.file_name = None
        self.layers_on = {}
        self.include_fill = False
        self.plan = None
        self.machine = None
        self._lock = threading.Lock()
        self._save_timer = None

    # ---------- settings ----------
    def _read_config(self):
        try:
            return json.loads(self.config_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save_config(self):
        try:
            self.config_file.parent.mkdir(parents=True, exist_ok=True)
            self.config_file.write_text(json.dumps({"plot": self.s.to_dict(), "plotter": self.conn, "ui": self.ui},
                                                   indent=2), encoding="utf-8")
        except OSError as e:
            self.emit({"type": "log", "msg": f"Could not save settings: {e}"})

    def init(self, open_path=None):
        """First call from the page. open_path: a file given on the command line, loaded now."""
        opened = None
        if open_path and Path(open_path).is_file():
            p = Path(open_path)
            opened = self.load_text(p.name, p.read_text(encoding="utf-8", errors="replace"))
        return {"settings": self.s.to_dict(), "conn": self.conn, "ui": self.ui, "opened": opened,
                "defaults": Settings().to_dict(), "status": self._status(), "ports": list_ports()}

    def ports(self):
        return list_ports()

    def set_conn(self, conn):
        self.conn.update({k: str(v) for k, v in conn.items() if k in CONN_DEFAULTS})
        self.save_config()

    def set_ui(self, ui):
        self.ui.update(ui)
        self._save_soon()

    def _save_soon(self, delay=1.0):
        """Save once the changes stop for a moment, so a slider drag writes the file once."""
        if self._save_timer:
            self._save_timer.cancel()
        self._save_timer = threading.Timer(delay, self.save_config)
        self._save_timer.daemon = True
        self._save_timer.start()

    # ---------- files ----------
    def load_text(self, name, text):
        """Load a drawing from its name and content (used by Open and by drag and drop)."""
        try:
            if name.lower().endswith(".svg") or text.lstrip()[:200].lstrip("﻿").startswith(("<?xml", "<svg")):
                drawing = load_svg(text.lstrip("﻿"))
                self.drawing, self.raw_gcode = drawing, None
            else:
                self.raw_gcode, self.drawing = text, None
        except Exception as e:  # a bad file must not break the app
            return {"error": f"Could not read {name}: {e}"}
        self.file_name = name
        fitted = False
        if self.drawing:
            self.s.stretch = 100.0  # a new drawing starts in its own proportions
            names = [L.name.lower() for L in self.drawing.layers]
            self.layers_on = {L.key: n not in ("paper", "background") for L, n in zip(self.drawing.layers, names)}
            if self.drawing.layers and not any(self.layers_on.values()):
                self.layers_on = {L.key: True for L in self.drawing.layers}
            self.include_fill = self.drawing.fill_only > 0 and not any(
                strokes_of(L, False) for L in self.drawing.layers)
            _, pw, ph, _ = self._layout()
            w, h = (ph, pw) if self.s.rotate else (pw, ph)
            k = self.s.scale / 100
            _, _, area_w, area_h = usable(self.s)
            if w * k > area_w or h * k * self.s.stretch / 100 > area_h:
                self.s.scale = fit_scale(pw, ph, self.s)
                self.s.center = True
                fitted = True
        return {"name": name, "kind": "svg" if self.drawing else "gcode", "fitted": fitted,
                "settings": self.s.to_dict(), "drawing": self._drawing_info()}

    def _drawing_info(self):
        d = self.drawing
        if not d:
            return None
        return {"page": [round(d.width, 2), round(d.height, 2)], "fill_only": d.fill_only,
                "include_fill": self.include_fill, "warnings": d.warnings,
                "layers": [{"key": L.key, "name": L.name, "color": L.color, "on": self.layers_on.get(L.key, True),
                            "count": len(strokes_of(L, True)),
                            "fill": sum(isinstance(s, tuple) for s in L.strokes)} for L in d.layers]}

    def save_gcode(self):
        text = self.current_gcode()
        if text is None:
            return {"error": "Nothing to save yet."}
        name = f"{self.conn.get('name') or 'plot'}.gcode"
        path = self.dialogs.save_file(name) if self.dialogs else None
        if not path:
            return None
        Path(path).write_text(text, encoding="utf-8")
        return {"saved": Path(path).name}

    def current_gcode(self):
        if self.raw_gcode is not None:
            return self.raw_gcode
        if self.plan and self.plan.strokes:
            return self.plan.gcode
        return None

    # ---------- plan ----------
    def update(self, settings, layers_on=None, include_fill=None):
        """Apply the form's settings and return the preview and the numbers to show."""
        with self._lock:
            self.s = Settings.from_dict({**self.s.to_dict(), **settings})
            if layers_on is not None:
                self.layers_on.update(layers_on)
            if include_fill is not None:
                self.include_fill = bool(include_fill)
            self._save_soon()
            return self._plan_result()

    def fit(self, settings):
        with self._lock:
            self.s = Settings.from_dict({**self.s.to_dict(), **settings})
            if self.drawing:
                _, pw, ph, _ = self._layout()
                self.s.scale = fit_scale(pw, ph, self.s)
                self.s.center = True
            self._save_soon()
            return {"settings": self.s.to_dict(), **self._plan_result()}

    def _layout(self):
        """The layers to draw and the size to place them by: the SVG's page, or the drawing's own outline when
        it reaches outside the page (shapes enlarged past it in Inkscape), so that what is drawn is what gets
        placed, scaled and measured. Returns (layers, width, height, notice or None)."""
        d = self.drawing
        layers = [(L.name, strokes_of(L, self.include_fill)) for L in d.layers if self.layers_on.get(L.key, True)]
        pts = [p for _, sts in layers for st in sts for p in st]
        if not pts:
            return layers, d.width, d.height, None
        x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
        y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
        out = max(-x0, -y0, x1 - d.width, y1 - d.height)
        if out <= OVERFLOW_TOL:
            return layers, d.width, d.height, None
        shifted = [(name, [[(x - x0, y - y0) for x, y in st] for st in sts]) for name, sts in layers]
        w, h = max(x1 - x0, 1e-3), max(y1 - y0, 1e-3)
        note = (f"The drawing reaches {out:.0f} mm outside its {d.width:g} × {d.height:g} mm SVG page, so it is "
                f"placed and scaled by its own outline, {w:.0f} × {h:.0f} mm at 100 %. In Inkscape, Edit → Resize "
                "Page to Selection makes the page match it.")
        return shifted, w, h, note

    def _plan_result(self):
        board = [self.s.board_w, self.s.board_h]
        if self.raw_gcode is not None:
            self.plan = None
            strokes, travels = preview_gcode(self.raw_gcode, self.s)
            bad = out_of_board(self.raw_gcode, self.s)
            return {"board": board, "page": None, "strokes": [_flat(simplify(s, PREVIEW_STEP)) for s in strokes],
                    "travels": [_flat(t) for t in travels[:MAX_TRAVELS]],
                    "notes": [out_of_board_message(bad, self.s)] if bad else [], "oob": bool(bad),
                    "stats": {"lines": self.raw_gcode.count("\n"), "strokes": len(strokes)}}
        if not self.drawing:
            self.plan = None
            return {"board": board, "page": None, "strokes": [], "travels": [], "notes": [], "stats": None,
                    "oob": False}
        layers, pw, ph, overflow = self._layout()
        p = self.plan = build_plan(layers, pw, ph, self.s)
        changes = sum(1 for line in p.gcode.splitlines() if line.startswith("M0 "))
        lo, hi = to_machine(*p.pen_min, self.s), to_machine(*p.pen_max, self.s)
        return {
            "board": board, "page": [round(v, 2) for v in p.page], "oob": p.out_of_bounds,
            "strokes": [_flat(simplify(s, PREVIEW_STEP)) for s in p.strokes],
            "travels": [_flat(t) for t in p.travels[:MAX_TRAVELS]],
            "notes": ([overflow] if overflow else []) + p.notes + self.drawing.warnings,
            "stats": {"draw_m": p.draw_len / 1000, "travel_m": p.travel_len / 1000, "lifts": p.lifts,
                      "seconds": p.seconds, "lines": p.gcode.count("\n"), "pen_changes": changes,
                      "range": [*lo, *hi] if p.strokes else None},
        }

    # ---------- plotter ----------
    def _status(self):
        m = self.machine
        if not m:
            return {"conn": "off"}
        st = m.status()
        conn = {"ready": "connected", "opening": "connecting"}.get(st["state"], "off" if st["state"] == "off"
                                                                     else "error")
        out = {"conn": conn, "port": st["port"], "firmware": st["firmware"]}
        if st["error"]:
            out["error"] = st["error"]
        job = st.get("job")
        if job:
            if job["pos"]:
                job = {**job, "pos": list(to_board(*job["pos"], self.s))}
            out["job"] = job
        return out

    def _push_status(self, *_):
        self.emit({"type": "status", **self._status()})

    def connect(self, conn=None):
        if conn:
            self.set_conn(conn)
        port = self.conn["port"].strip()
        if not port:
            return {"error": "Choose the plotter's serial port first. Plug in its USB cable, then press Refresh."}
        try:
            baud = int(self.conn["baud"])
        except ValueError:
            return {"error": "The baud rate must be a number, such as 250000."}
        self.disconnect()
        self.machine = Marlin(port, baud, on_log=lambda m: self.emit({"type": "log", "msg": m}),
                              on_status=self._push_status,
                              on_prompt=lambda p: self.emit({"type": "prompt", "prompt": p}),
                              opener=self.opener, trace_path=self.trace_path())
        self.machine.connect()
        return self._status()

    def trace_path(self):
        """Every line sent to and received from the plotter in the last connection, for debugging."""
        try:
            self.config_file.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        return self.config_file.parent / "serial.log"

    def disconnect(self):
        m = self.machine
        if m:
            if m.job and m.job.state in BUSY:
                return {"error": "A plot is running. Stop it before disconnecting.", **self._status()}
            m.disconnect()
            self.machine = None
        return self._status()

    def _need_machine(self):
        if not (self.machine and self.machine.connected):
            raise RuntimeError("Connect to the plotter first.")
        return self.machine

    def _try(self, fn):
        try:
            fn()
            return {"ok": True}
        except Exception as e:
            return {"error": str(e)}

    def gcode_line(self, line):
        lines = [x for x in (line or "").splitlines() if x.strip()]
        if not lines:
            return {"ok": True}
        bad = out_of_board("\n".join(lines), self.s)
        if bad:
            return {"error": f"Not sent: X{bad[0][1]:g} Y{bad[0][2]:g} is off the board "
                             f"(X ±{self.s.board_w / 2:g}, Y ±{self.s.board_h / 2:g})."}
        return self._try(lambda: self._need_machine().send_lines(lines))

    def shadow(self):
        """Move the raised pen around the convex hull of what would be drawn, to place the paper under it."""
        s = self.s
        if self.raw_gcode is not None:
            strokes, _ = preview_gcode(self.raw_gcode, s)
        elif self.plan:
            if self.plan.out_of_bounds:
                return {"error": "Not traced. " + self.plan.bounds_message}
            strokes = self.plan.strokes
        else:
            strokes = []
        hull = convex_hull([tuple(p) for st in strokes for p in st])
        if not hull:
            return {"error": "Nothing to trace yet. Open an SVG with visible strokes."}
        f = s.travel_speed * 60 / 2
        moves = [f"G0 X{mx:.2f} Y{my:.2f} F{f:g}" for mx, my in (to_machine(x, y, s) for x, y in hull + hull[:1])]
        return self.gcode_line("\n".join(["G90", pen_up(s)] + moves))

    def jog(self, what, step=None):
        s = self.s
        if what == "home":
            return self.gcode_line(f"{pen_up(s)}\nG28 X Y")
        if what == "up":
            return self.gcode_line(pen_up(s))
        if what == "down":
            return self.gcode_line(pen_down(s))
        if what == "center":
            return self.gcode_line(f"{pen_up(s)}\nG90\nG0 X0 Y0 F{s.travel_speed * 60:g}")
        if what == "top":
            # centre top of the usable area: the band under the motors is kept clear, the belts are too flat there
            ux, uy, uw, uh = usable(s)
            x, y = to_machine(ux + uw / 2, uy + uh, s)
            return self.gcode_line(f"{pen_up(s)}\nG90\nG0 X{x:.2f} Y{y:.2f} F{s.travel_speed * 60:g}")
        if what == "motors_off":
            return self.gcode_line("M18")
        if what in ("left", "right", "upward", "downward"):
            try:
                step = float(step or 10)
            except (TypeError, ValueError):
                return {"error": "The jog step must be a number."}
            dx, dy = {"left": (-step, 0), "right": (step, 0), "upward": (0, step), "downward": (0, -step)}[what]
            # relative: the firmware knows where the pen is; it refuses moves past its limits itself
            return self._try(lambda: self._need_machine().send_lines(
                ["G91", f"G0 X{dx:g} Y{dy:g} F{s.travel_speed * 60:g}", "G90"]))
        if what == "outline":
            if not self.plan:
                return {"error": "Load an SVG first: the outline is the page's place on the board."}
            x, y, w, h = self.plan.page
            off = bounds_message((x, y), (x + w, y + h), s, what="page")
            if off:
                return {"error": "Not traced. " + off}
            f = s.travel_speed * 60 / 2
            pts = [(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)]
            moves = []
            for px, py in pts:
                mx, my = to_machine(px, py, s)
                moves.append(f"G0 X{mx:.2f} Y{my:.2f} F{f:g}")
            return self.gcode_line("\n".join(["G90", pen_up(s)] + moves))
        return {"error": "Unknown command."}

    def job(self, cmd):
        m = self.machine
        if cmd == "estop":
            if m:
                m.emergency_stop()
            return {"ok": True}
        if cmd == "quickstop":
            return self._try(lambda: self._need_machine().quick_stop(pen_up(self.s)))
        if cmd == "continue":
            return self._try(lambda: self._need_machine().cont())
        if cmd not in ("pause", "resume", "stop"):
            return {"error": "Unknown command."}
        return self._try(lambda: getattr(self._need_machine(), cmd)())

    def answer_prompt(self, choice):
        return self._try(lambda: self._need_machine().answer_prompt(int(choice)))

    def check_send(self):
        """What the page should confirm before sending, or why it cannot send."""
        text = self.current_gcode()
        if text is None:
            return {"error": "Nothing to plot yet. Open an SVG with visible strokes."}
        bad = out_of_board(text, self.s)  # checked on the exact text that would be sent
        if bad:
            return {"error": self.plan.bounds_message if self.plan and self.plan.out_of_bounds
                    else out_of_board_message(bad, self.s)}
        if not (self.machine and self.machine.connected):
            return {"error": "Connect to the plotter first."}
        if self.machine.job and self.machine.job.state in BUSY:
            return {"error": "A plot is already running."}
        est = self.plan.seconds if self.raw_gcode is None and self.plan else None
        changes = sum(1 for line in text.splitlines() if re.match(r"\s*M0?[01]\b", line.upper()))
        return {"ok": True, "seconds": est, "pen_changes": changes}

    def send(self):
        chk = self.check_send()
        if "error" in chk:
            return chk
        text = self.current_gcode()
        plan = self.plan if self.raw_gcode is None else None
        name = self.file_name or self.conn.get("name") or "plot"
        job = Job(text.splitlines(), plan.times if plan else None, name=name, pen_up=pen_up(self.s),
                  pen_down=pen_down(self.s))
        self.save_config()
        return self._try(lambda: self.machine.start_job(job))

    def close(self):
        if self._save_timer:
            self._save_timer.cancel()
        self.save_config()
        m = self.machine
        if m:
            m.disconnect()
            self.machine = None
