import json
import tempfile
import unittest
from pathlib import Path

from plotter.session import Session
from tests.fake_marlin import FakeMarlin
from tests.test_core import ATTRACTOR_SVG
from tests.test_marlin import wait_for

BIG_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="3000mm" height="1000mm" viewBox="0 0 3000 1000">
<path d="M0,0 L3000,1000" stroke="black" fill="none"/></svg>"""


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Path(self.tmp.name) / "settings.json"
        self.events = []
        self.fake = FakeMarlin()
        self.s = Session(self.events.append, config_file=self.cfg, opener=lambda port, baud: self.fake)

    def tearDown(self):
        self.s.close()
        self.tmp.cleanup()

    def connect(self):
        r = self.s.connect({"port": "FAKE", "baud": "250000"})
        self.assertNotIn("error", r)
        self.assertTrue(wait_for(lambda: self.s.machine.connected))

    def test_load_svg_skips_paper_and_fits_huge_board(self):
        r = self.s.load_text("a.svg", ATTRACTOR_SVG)
        self.assertEqual(r["kind"], "svg")
        self.assertFalse(r["fitted"])  # A4 fits the Huge easily
        layers = {L["name"]: L for L in r["drawing"]["layers"]}
        self.assertFalse(layers["paper"]["on"])
        self.assertTrue(layers["1"]["on"])
        r = self.s.load_text("big.svg", BIG_SVG)
        self.assertTrue(r["fitted"])
        self.assertEqual(r["settings"]["scale"], 43.2)  # (1336 - 2 * 20) / 3000

    def test_several_drawings_are_plotted_one_after_the_other(self):
        a = self.s.load_text("a.svg", ATTRACTOR_SVG)
        b = self.s.load_text("b.svg", ATTRACTOR_SVG)
        self.assertEqual((b["count"], b["id"]), (2, a["id"] + 1))
        r = self.s.update({"scale": 50, "center": False, "origin_x": 100, "origin_y": 100})  # b only
        self.assertEqual([it["id"] for it in r["items"]], [a["id"], b["id"]])
        self.assertEqual(r["sel"], b["id"])
        self.assertEqual(r["items"][1]["page"][:2], [100, 100])
        self.assertNotEqual(r["items"][0]["page"][:2], [100, 100])
        gcode = self.s.current_gcode()
        self.assertEqual(gcode.count("G28 X Y"), 1)  # one header
        self.assertEqual(gcode.count("M400"), 1)     # one footer
        self.assertIn("M0 Done a.svg. Next b.svg, then continue", gcode)
        # selecting a gives its own settings back
        sel = self.s.select(a["id"])
        self.assertEqual(sel["settings"]["scale"], 100)
        self.assertEqual(sel["result"]["sel"], a["id"])

        self.connect()
        self.assertEqual(self.s.send(), {"ok": True})
        job = self.s.machine.job
        self.assertTrue(wait_for(lambda: job.waiting))  # waits after a, for b
        self.assertIn("Next b.svg", job.waiting)
        self.assertEqual(self.s.job("continue"), {"ok": True})
        self.assertTrue(wait_for(lambda: job.state == "done"))

    def test_duplicate_and_remove(self):
        a = self.s.load_text("a.svg", ATTRACTOR_SVG)
        page = self.s.update({})["page"]
        c = self.s.duplicate(a["id"])
        self.assertEqual((c["count"], c["name"]), (2, "a.svg"))
        self.assertNotEqual(c["id"], a["id"])
        cpage = c["result"]["page"]
        self.assertAlmostEqual(cpage[0], page[0] + 10, places=1)  # a little right of and below it
        self.assertAlmostEqual(cpage[1], page[1] - 10, places=1)
        self.assertEqual(cpage[2:], page[2:])
        r = self.s.remove(c["id"])
        self.assertEqual((r["count"], r["id"], r["removed"]), (1, a["id"], "a.svg"))
        r = self.s.remove(a["id"])
        self.assertEqual((r["count"], r["id"], r["result"]["items"]), (0, None, []))
        self.assertIn("error", self.s.duplicate(a["id"]))
        self.assertIsNone(self.s.current_gcode())

    def test_update_returns_preview(self):
        self.s.load_text("a.svg", ATTRACTOR_SVG)
        r = self.s.update({"scale": 100})
        self.assertEqual(r["board"], [1336, 2000])
        self.assertEqual(len(r["items"][0]["strokes"]), 2)
        self.assertEqual(r["stats"]["lifts"], 2)
        self.assertFalse(r["oob"])
        x0, y0, x1, y1 = r["stats"]["range"]
        # centred across, and in the height below the 250 mm band under the motors: 125 mm below the origin
        self.assertTrue(-148.5 <= x0 < x1 <= 148.5 and -230 <= y0 < y1 <= -20, (x0, x1, y0, y1))
        r = self.s.update({}, layers_on={"paper": True})
        self.assertEqual(len(r["items"][0]["strokes"]), 3)

    def test_drawing_outside_its_page_is_placed_by_its_outline(self):
        # an A4 page whose rectangle was enlarged far past it in Inkscape, as in a plot that went wrong
        svg = """<svg xmlns="http://www.w3.org/2000/svg" width="210mm" height="297mm" viewBox="0 0 210 297">
        <rect x="-115" y="-384" width="528" height="902" fill="none" stroke="black"/></svg>"""
        r = self.s.load_text("big.svg", svg)
        self.assertFalse(r["fitted"])  # 902 mm tall fits at 100 % in the 1750 mm below the band
        p = self.s.update({})
        self.assertIn("outside its 210 × 297 mm SVG page", p["notes"][0])
        x, y, w, h = p["page"]
        self.assertAlmostEqual(w / h, 528 / 902, places=3)  # the drawing's size, not the page's
        xs, ys = p["items"][0]["strokes"][0][0::2], p["items"][0]["strokes"][0][1::2]
        self.assertAlmostEqual(min(xs), x, delta=0.1)
        self.assertAlmostEqual(max(ys), y + h, delta=0.1)
        self.assertLessEqual(y + h, 2000 - 250)  # and below the band under the motors
        # a drawing inside its page is still placed by the page
        self.s.remove(r["id"])
        self.s.load_text("a.svg", ATTRACTOR_SVG)
        self.assertFalse(any("outside its" in n for n in self.s.update({})["notes"]))

    def test_pen_change_counted(self):
        self.s.load_text("a.svg", ATTRACTOR_SVG)
        r = self.s.update({"pen_change": True}, layers_on={"paper": True})
        self.assertEqual(r["stats"]["pen_changes"], 2)

    def test_gcode_file(self):
        r = self.s.load_text("x.gcode", "G90\nM280 P0 S90\nG0 X10 Y10\nM280 P0 S25\nG1 X20 Y10\nM280 P0 S90\n")
        self.assertEqual(r["kind"], "gcode")
        p = self.s.update({})
        self.assertEqual(p["items"][0]["strokes"], [[678, 1010, 688, 1010]])
        self.assertFalse(p["oob"])
        self.s.load_text("x.gcode", "G0 X0 Y0\nG1 X900 Y0\n")
        p = self.s.update({})
        self.assertTrue(p["oob"])
        self.assertIn("line 2", p["notes"][0])

    def test_bad_file(self):
        self.assertIn("error", self.s.load_text("a.svg", "<svg"))

    def test_send_needs_drawing_and_plotter(self):
        self.assertIn("Nothing to plot", self.s.check_send()["error"])
        self.s.load_text("a.svg", ATTRACTOR_SVG)
        self.s.update({})
        self.assertIn("Connect", self.s.check_send()["error"])

    def test_off_board_plot_refused(self):
        self.connect()
        self.s.load_text("a.svg", ATTRACTOR_SVG)
        self.s.update({"center": False, "origin_x": 1300, "origin_y": 0})
        err = self.s.check_send()["error"]
        self.assertIn("right edge", err)

    def test_plot_end_to_end(self):
        self.connect()
        self.s.load_text("a.svg", ATTRACTOR_SVG)
        self.s.update({})
        chk = self.s.check_send()
        self.assertTrue(chk["ok"])
        self.assertEqual(self.s.send(), {"ok": True})
        self.assertTrue(wait_for(lambda: self.s.machine.job.state == "done"))
        sent = [c for c in self.fake.executed if c not in ("M115", "M876 P1")]
        expected = [line.split(";")[0].strip() for line in self.s.plan.gcode.splitlines()]
        self.assertEqual(sent, [x for x in expected if x])
        st = [e for e in self.events if e["type"] == "status"][-1]
        self.assertEqual(st["job"]["state"], "done")

    def test_manual_moves_checked_against_the_board(self):
        self.connect()
        self.assertIn("off the board", self.s.gcode_line("G0 X700 Y0")["error"])
        self.assertEqual(self.s.gcode_line("G0 X600 Y0"), {"ok": True})
        self.assertEqual(self.s.jog("right", 10), {"ok": True})
        self.assertTrue(wait_for(lambda: "G0 X10 Y0 F3000" in self.fake.executed))
        self.assertEqual(self.s.jog("up"), {"ok": True})
        self.assertTrue(wait_for(lambda: "M280 P0 S90 T150" in self.fake.executed))

    def test_top_goes_below_the_motors_band(self):
        self.connect()
        self.assertEqual(self.s.jog("top"), {"ok": True})
        # board 1336 x 2000 centred on the origin, less the 250 mm band at the top
        self.assertTrue(wait_for(lambda: "G0 X0.00 Y750.00 F3000" in self.fake.executed), self.fake.executed[-3:])

    def test_quick_stop_stays_connected(self):
        self.connect()
        self.assertEqual(self.s.job("quickstop"), {"ok": True})
        self.assertTrue(wait_for(lambda: "M410" in self.fake.executed))
        self.assertTrue(self.s.machine.connected)

    def test_shadow_traces_the_hull_pen_up(self):
        self.connect()
        self.assertIn("error", self.s.shadow())
        self.s.load_text("a.svg", ATTRACTOR_SVG)
        self.s.update({})
        self.assertEqual(self.s.shadow(), {"ok": True})
        self.assertTrue(wait_for(lambda: sum(c.startswith("G0 X") and c.endswith("F1500") for c in self.fake.executed) >= 3))
        i = self.fake.executed.index("G90", len(self.fake.executed) - 50)
        self.assertEqual(self.fake.executed[i + 1], "M280 P0 S90 T150")  # pen up first
        moves = [c for c in self.fake.executed[i + 2:] if c.startswith("G0 X")]
        self.assertEqual(moves[0], moves[-1])  # a closed loop

    def test_trace_page(self):
        self.connect()
        self.assertIn("error", self.s.jog("outline"))
        self.s.load_text("a.svg", ATTRACTOR_SVG)
        self.s.update({})
        self.assertEqual(self.s.jog("outline"), {"ok": True})
        self.assertTrue(wait_for(lambda: "G0 X-148.50 Y-230.00 F1500" in self.fake.executed))

    def test_no_port(self):
        self.assertIn("serial port", self.s.connect({"port": ""})["error"])

    def test_settings_persist(self):
        self.s.update({"pen_down_angle": 30})
        self.s.set_conn({"port": "/dev/cu.usbmodem1", "baud": "115200"})
        self.s.close()
        data = json.loads(self.cfg.read_text())
        self.assertEqual(data["plot"]["pen_down_angle"], 30)
        self.assertEqual(data["plotter"]["port"], "/dev/cu.usbmodem1")
        again = Session(lambda e: None, config_file=self.cfg)
        self.assertEqual(again.s.pen_down_angle, 30)
        self.assertEqual(again.conn["baud"], "115200")


if __name__ == "__main__":
    unittest.main()
