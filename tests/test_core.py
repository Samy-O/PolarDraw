import math
import unittest

from plotter.gcode import (Settings, build_plan, convex_hull, fit_scale, order_strokes, out_of_board, place, preview_gcode,
                           to_machine)
from plotter.svgload import load_svg, parse_length, strokes_of

# Same shape as attractor-plotter's export: mm page, a paper layer, one pen layer.
ATTRACTOR_SVG = """<svg xmlns="http://www.w3.org/2000/svg" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape"
 width="297mm" height="210mm" viewBox="0 0 297 210">
<g id="paper" inkscape:groupmode="layer" inkscape:label="paper">
<rect width="297" height="210" fill="#fff"/>
<rect x="0.15" y="0.15" width="296.7" height="209.7" fill="none" stroke="#000" stroke-width="0.3"/>
</g>
<g id="layer1" inkscape:groupmode="layer" inkscape:label="1" fill="none" stroke="#123456" stroke-width="0.3">
<path d="M10,10 L20,10 L20,20"/>
<path d="M100,100 L110,100"/>
</g>
</svg>"""


class SvgTests(unittest.TestCase):
    def test_lengths(self):
        self.assertAlmostEqual(parse_length("210mm"), 210)
        self.assertAlmostEqual(parse_length("1in"), 25.4)
        self.assertAlmostEqual(parse_length("96"), 25.4)
        self.assertIsNone(parse_length("100%"))

    def test_attractor_export(self):
        d = load_svg(ATTRACTOR_SVG)
        self.assertEqual((d.width, d.height), (297, 210))
        self.assertEqual([L.name for L in d.layers], ["paper", "1"])
        paper, pen = d.layers
        self.assertEqual(len(strokes_of(paper, False)), 1)  # the outline; the filled background is fill-only
        self.assertEqual(len(strokes_of(paper, True)), 2)
        self.assertEqual(d.fill_only, 1)
        self.assertEqual(pen.color, "#123456")
        self.assertEqual(strokes_of(pen, False)[0], [(10, 10), (20, 10), (20, 20)])

    def test_viewbox_and_transforms(self):
        svg = """<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="50mm" viewBox="0 0 200 100">
        <g transform="translate(10,0)"><line x1="0" y1="0" x2="20" y2="0" stroke="black"/></g>
        <circle cx="100" cy="50" r="20" style="stroke:red;fill:none"/>
        <text>hi</text></svg>"""
        d = load_svg(svg)
        line, circle = strokes_of(d.layers[0], False)
        self.assertEqual(line, [(5.0, 0.0), (15.0, 0.0)])  # translate in user units, then 0.5 mm per unit
        radii = [math.dist(p, (50, 25)) for p in circle]
        self.assertTrue(all(abs(r - 10) < 1e-6 for r in radii))
        self.assertGreater(len(circle), 100)  # 62.8 mm of circle in 0.25 mm segments
        self.assertEqual(d.warnings, ["1 text element ignored (convert to paths to plot)"])

    def test_hidden_and_defs(self):
        svg = """<svg xmlns="http://www.w3.org/2000/svg" width="10mm" height="10mm" viewBox="0 0 10 10">
        <defs><path d="M0,0 L5,5" stroke="black"/></defs>
        <g style="display:none"><path d="M0,0 L5,5" stroke="black"/></g>
        <path d="M0,0 L5,5" stroke="black" visibility="hidden"/>
        <path d="M1,1 Q5,9 9,1" stroke="black"/></svg>"""
        d = load_svg(svg)
        strokes = strokes_of(d.layers[0], False)
        self.assertEqual(len(strokes), 1)
        self.assertEqual(strokes[0][0], (1, 1))
        self.assertEqual(strokes[0][-1], (9, 1))



def small(**kw):
    """A 200 x 200 board, origin of the machine in its middle, no band kept clear under the motors."""
    kw.setdefault("top_clearance", 0)
    return Settings(board_w=200, board_h=200, **kw)


class PlanTests(unittest.TestCase):
    def test_place_flips_y_and_centres(self):
        (st,), page = place([[(0, 0), (100, 50)]], 100, 50, small())
        self.assertEqual(page, (50, 75, 100, 50))
        self.assertEqual(st, [(50, 125), (150, 75)])  # page top-left -> top-left of the page area

    def test_rotate(self):
        s = small(center=False, rotate=True)
        (st,), page = place([[(0, 0), (100, 0)]], 100, 50, s)
        self.assertEqual(page[2:], (50, 100))
        self.assertEqual(st, [(50, 100), (50, 0)])  # the page's top edge becomes its right edge

    def test_convex_hull(self):
        pts = [(0, 0), (2, 0), (1, 1), (2, 2), (0, 2), (1, 0), (0, 0)]
        self.assertEqual(convex_hull(pts), [(0, 0), (2, 0), (2, 2), (0, 2)])
        self.assertEqual(convex_hull([(1, 1)]), [(1, 1)])

    def test_stretch_scales_the_height_only(self):
        s = small(center=False, stretch=50)
        (st,), page = place([[(0, 0), (100, 50)]], 100, 50, s)
        self.assertEqual(page, (0, 0, 100, 25))
        self.assertEqual(st, [(0, 25), (100, 0)])
        s.rotate = True  # along the board's height still, whichever way the page is turned
        (st,), page = place([[(0, 0), (100, 0)]], 100, 50, s)
        self.assertEqual(page[2:], (50, 50))
        self.assertEqual(st, [(50, 50), (50, 0)])

    def test_fit_counts_the_stretch(self):
        s = small(fit_margin=0, stretch=200)
        self.assertEqual(fit_scale(100, 100, s), 100)  # 100 wide, 200 high on a 200 x 200 board

    def test_machine_coordinates_are_centred(self):
        s = Settings()  # Makelangelo Huge
        self.assertEqual(to_machine(0, 0, s), (-668, -1000))
        self.assertEqual(to_machine(668, 1000, s), (0, 0))

    def test_fit(self):
        s = small(fit_margin=5)
        self.assertEqual(fit_scale(297, 210, s), 63.9)  # (200 - 2 * 5) / 297
        s.scale = fit_scale(297, 210, s)
        self.assertFalse(build_plan([("1", [[(0, 0), (297, 210)]])], 297, 210, s).out_of_bounds)
        s.scale = 100
        plan = build_plan([("1", [[(0, 0), (297, 210)]])], 297, 210, s)
        self.assertTrue(plan.out_of_bounds)
        self.assertIn("too large", plan.bounds_message)

    def test_order_strokes(self):
        strokes = [[(100, 0), (90, 0)], [(0, 0), (10, 0)], [(50, 0), (11, 0)]]
        out = order_strokes(strokes, start=(0, 0))
        self.assertEqual(out, [[(0, 0), (10, 0)], [(11, 0), (50, 0)], [(90, 0), (100, 0)]])

    def test_order_many(self):
        import random
        rnd = random.Random(1)
        strokes = [[(rnd.uniform(0, 200), rnd.uniform(0, 200)), (rnd.uniform(0, 200), rnd.uniform(0, 200))]
                   for _ in range(3000)]
        out = order_strokes(strokes)
        self.assertEqual(len(out), 3000)
        self.assertEqual(sorted(map(lambda s: tuple(sorted(s)), out)), sorted(map(lambda s: tuple(sorted(s)), strokes)))

    def test_gcode(self):
        s = small(optimize=False)
        plan = build_plan([("1", [[(0, 0), (100, 0), (100, 50)]])], 100, 50, s)
        body = plan.gcode.split("; ---- drawing ----\n")[1].splitlines()
        # page 100 x 50 centred: page (0,0) is board (50,125), machine (-50,25)
        self.assertEqual(body[:5], ["G0 X-50 Y25 F3000", "M280 P0 S25 T250 ; pen down", "G1 X50 Y25 F3000",
                                    "G1 X50 Y-25", "M280 P0 S90 T150 ; pen up"])
        self.assertIn("G28 X Y", plan.gcode)
        self.assertNotIn("M18", plan.gcode)  # motors off would drop the gondola
        self.assertEqual(plan.lifts, 1)
        self.assertAlmostEqual(plan.draw_len, 150)
        self.assertEqual(len(plan.times), len(plan.gcode.splitlines()))
        self.assertAlmostEqual(plan.seconds, 150 / 50 + 0.25 + 0.15)
        self.assertEqual(plan.times[-1], plan.seconds)

    def test_pen_change_between_layers(self):
        s = small(pen_change=True)
        layers = [("red", [[(0, 0), (10, 0)]]), ("blue; x", [[(0, 10), (10, 10)]])]
        g = build_plan(layers, 100, 50, s).gcode
        m0 = [line for line in g.splitlines() if line.startswith("M0 ")]
        self.assertEqual(m0, ["M0 Pen for layer red, then continue", "M0 Pen for layer blue  x, then continue"])
        # the pen is up at each change
        lines = g.splitlines()
        i = lines.index(m0[1])
        self.assertTrue(lines[i - 1].startswith("M280 P0 S90"))
        s.pen_change = False
        self.assertNotIn("M0 ", build_plan(layers, 100, 50, s).gcode)

    def test_bounds_message(self):
        s = small(center=False, origin_x=150, origin_y=0)
        plan = build_plan([("1", [[(0, 0), (100, 0)]])], 100, 50, s)
        self.assertTrue(plan.out_of_bounds)
        self.assertEqual(plan.bounds_message,
                         "The drawing goes 50 mm past the right edge of the board. Move it 50 mm to the left.")

    def test_custom_pen_templates(self):
        s = small(pen_up_gcode="M3 S{pen_up_angle}", pen_down_gcode="M3 S{pen_down_angle}", pen_up_angle=10,
                  pen_down_angle=60)
        g = build_plan([("1", [[(0, 0), (10, 0)]])], 100, 50, s).gcode
        self.assertIn("M3 S60", g)
        self.assertIn("M3 S10", g)

    def test_preview_existing_gcode(self):
        s = small()
        text = ("G90\nM280 P0 S90 T150\nG0 X-50 Y0\nM280 P0 S25 T250\nG1 X0 Y0\nG1 X0 Y10\n"
                "M280 P0 S90\nG0 X50 Y50\n")
        strokes, travels = preview_gcode(text, s)
        self.assertEqual(strokes, [[(50, 100), (100, 100), (100, 110)]])  # board coordinates
        self.assertEqual(travels[-1], ((100, 110), (150, 150)))
        # without M280: G1 draws, G0 travels
        strokes, _ = preview_gcode("G0 X0 Y0\nG1 X10 Y0\nG0 X20 Y0\n", s)
        self.assertEqual(strokes, [[(100, 100), (110, 100)]])

    def test_out_of_board(self):
        s = small()
        self.assertEqual(out_of_board("G0 X0 Y0\nG1 X100 Y-100\n", s), [])
        self.assertEqual(out_of_board("G0 X0 Y0\nG1 X101 Y0 ; too far\nG1 X0 Y0\n", s), [(2, 101, 0)])
        self.assertEqual(out_of_board("G91\nG0 X60\nG0 X60\n", s), [(3, 120, 0)])
        self.assertEqual(out_of_board("N5 G1 X150 Y0*12\n", s), [(1, 150, 0)])

    def test_centre_and_fit_keep_clear_of_the_motors(self):
        s = small(top_clearance=50, fit_margin=0)
        (_,), page = place([[(0, 0), (100, 50)]], 100, 50, s)
        self.assertEqual(page, (50, 50, 100, 50))  # centred in the 150 mm below the band
        self.assertEqual(fit_scale(100, 100, s), 150)
        plan = build_plan([("1", [[(0, 0), (100, 0)]])], 100, 50, small(top_clearance=50, center=False, origin_y=120))
        self.assertIn("20 mm into the 50 mm band under the motors", plan.top_message)
        self.assertFalse(plan.out_of_bounds)  # a warning, not a refusal
        self.assertEqual(build_plan([("1", [[(0, 0), (100, 0)]])], 100, 50, small(top_clearance=50)).top_message, "")

    def test_settings_roundtrip(self):
        s = Settings(scale=50, pen_change=True)
        self.assertEqual(Settings.from_dict(s.to_dict()), s)
        self.assertEqual(Settings.from_dict({"unknown": 1, "scale": 7}).scale, 7)
