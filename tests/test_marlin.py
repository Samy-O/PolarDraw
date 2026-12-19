import time
import unittest

from plotter.marlin import Job, Marlin, checksum, clean, numbered
from tests.fake_marlin import FakeMarlin


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


UP, DOWN = "M280 P0 S90 T150", "M280 P0 S25 T250"


def drawing(n):
    lines = ["G28 X Y", UP]
    for i in range(n):
        lines += [f"G0 X{i} Y0 F3000", DOWN, f"G1 X{i} Y10 F3000", UP]
    return lines


class ProtocolTests(unittest.TestCase):
    def test_checksum_and_numbering(self):
        # the same as the Makelangelo software's generateChecksum
        self.assertEqual(checksum("N1 G28"), 0x4E ^ 0x31 ^ 0x20 ^ 0x47 ^ 0x32 ^ 0x38)
        self.assertEqual(numbered(3, "G1 X1"), f"N3 G1 X1*{checksum('N3 G1 X1')}\n".encode())

    def test_clean(self):
        self.assertEqual(clean("G1 X1 ; draw"), "G1 X1")
        self.assertEqual(clean("N12 G1 X1*99"), "G1 X1")
        self.assertEqual(clean("   ; only a comment"), "")


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeMarlin()
        self.logs, self.statuses, self.prompts = [], [], []
        self.m = Marlin("FAKE", on_log=self.logs.append, on_status=self.statuses.append,
                        on_prompt=self.prompts.append, opener=lambda port, baud: self.fake, boot_wait=1.0,
                        timeout=0.5)
        self.m.connect()
        self.assertTrue(wait_for(lambda: self.m.connected), self.logs)
        self.assertTrue(wait_for(lambda: "M876 P1" in self.fake.executed))

    def tearDown(self):
        self.m.disconnect()

    def run_job(self, lines, **kw):
        job = Job(lines, **kw)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.state in ("done", "failed", "stopped")), (job.state, self.logs[-5:]))
        return job

    def plotted(self):
        return [c for c in self.fake.executed if c not in ("M115", "M876 P1")]

    def test_connect_resets_line_numbers_and_asks_who(self):
        self.assertEqual(self.fake.received[0], "M110 N0")
        self.assertIn("M115", self.fake.executed)
        self.assertIn("Marlin 2.1", self.m.firmware)

    def test_job_streams_every_line_once_in_order(self):
        lines = ["; comment", ""] + drawing(200)
        job = self.run_job(lines, pen_up=UP, pen_down=DOWN, name="t")
        self.assertEqual(job.state, "done")
        self.assertEqual(self.plotted(), [clean(x) for x in lines if clean(x)])
        self.assertLessEqual(self.fake.max_unanswered, 4)
        self.assertEqual(job.progress()[0], 1.0)

    def test_replies_cut_in_pieces_do_not_stall(self):
        # readline() returns part of a line when the port's timeout falls in it: "o", then "k\n"
        self.fake.split = True
        self.m.timeout = 60  # a lost "ok" would only be recovered after this
        job = Job(drawing(100))
        start = time.monotonic()
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.state == "done", 10), (job.done, len(job.lines)))
        self.assertLess(time.monotonic() - start, 10)
        self.assertFalse(any("No answer" in x for x in self.logs))

    def test_trace_file(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "serial.log"
            fake = FakeMarlin()
            m = Marlin("FAKE", opener=lambda port, baud: fake, boot_wait=1.0, trace_path=path)
            m.connect()
            self.assertTrue(wait_for(lambda: m.connected))
            m.send_lines(["G0 X1 Y2"])
            self.assertTrue(wait_for(lambda: "G0 X1 Y2" in fake.executed))
            m.disconnect()
            text = path.read_text()
            self.assertIn("> N", text)
            self.assertIn("G0 X1 Y2*", text)
            self.assertIn("< ok", text)

    def test_damaged_line_is_sent_again(self):
        self.fake.corrupt = {10, 11, 50}
        job = self.run_job(drawing(50))
        self.assertEqual(job.state, "done")
        self.assertEqual(self.plotted(), [clean(x) for x in drawing(50)])
        self.assertTrue(any("Resending" in x for x in self.logs))

    def test_lost_line_is_sent_again_after_timeout(self):
        n0 = self.m._next_n
        self.fake.swallow = {n0 + 5}
        job = self.run_job(drawing(20))
        self.assertEqual(job.state, "done")
        self.assertEqual(self.plotted(), [clean(x) for x in drawing(20)])

    def test_manual_refused_while_plotting(self):
        job = Job(drawing(2000), pen_up=UP, pen_down=DOWN)
        self.m.start_job(job)
        with self.assertRaises(RuntimeError):
            self.m.send_lines(["G0 X0"])
        self.m.stop()
        self.assertTrue(wait_for(lambda: job.state == "stopped"))
        self.assertEqual(self.fake.executed[-1], UP)  # Stop lifts the pen
        self.assertLess(job.done, len(job.lines))

    def test_quick_stop_ends_the_plot_at_once(self):
        job = Job(drawing(2000), pen_up=UP, pen_down=DOWN)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.done > 40))
        self.m.quick_stop()
        self.assertIn("M410", self.fake.received)  # outside the numbering: the emergency parser takes it at once
        self.assertTrue(wait_for(lambda: job.state == "stopped"))
        self.assertEqual(self.fake.executed[-2:], ["M410", UP])  # after what was queued: stop again, lift the pen
        self.assertLess(job.done, len(job.lines))
        self.assertEqual(self.m.state, "ready")
        self.m.send_lines(["G0 X5 Y5"])  # still connected
        self.assertTrue(wait_for(lambda: self.fake.executed[-1] == "G0 X5 Y5"))

    def test_quick_stop_drops_waiting_manual_moves(self):
        self.m.max_in_flight = 1
        self.m.send_lines([f"G0 X{i} Y0" for i in range(50)])
        self.m.quick_stop(pen_up=UP)
        self.assertTrue(wait_for(lambda: self.fake.executed[-1:] == [UP]))
        moves = [c for c in self.fake.executed if c.startswith("G0 X")]
        self.assertLess(len(moves), 5)

    def test_pause_lifts_pen_and_resume_puts_it_back(self):
        lines = drawing(3000)
        job = Job(lines, pen_up=UP, pen_down=DOWN)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.done > 40))
        self.m.pause()
        self.assertTrue(wait_for(lambda: job.state == "paused"))
        self.assertEqual(self.fake.executed[-1], UP)
        at = len(self.fake.executed)
        self.m.send_lines(["G0 X500 Y500"])  # moving by hand while paused is allowed
        self.assertTrue(wait_for(lambda: "G0 X500 Y500" in self.fake.executed))
        was_down, where = job.pen_down_now, job.last_xy
        self.m.resume()
        self.assertTrue(wait_for(lambda: job.state == "done", 15))
        after = self.fake.executed[at + 1:at + 4]
        self.assertEqual(after[0], UP)
        self.assertTrue(after[1].startswith(f"G0 X{where[0]:g} Y{where[1]:g}"))
        if was_down:
            self.assertEqual(after[2], DOWN)
        # the job's own lines all went through, in order, around the pause's own lines
        it = iter(self.fake.executed)
        self.assertTrue(all(any(c == x for x in it) for c in lines))
        # and nothing twice: M115 and M876 at connect, pen up at the pause, the move by hand, then the way back
        self.assertEqual(len(self.fake.executed), len(lines) + 2 + 1 + 1 + 2 + (1 if was_down else 0))

    def test_pen_change_waits_for_continue(self):
        lines = ["G0 X0 Y0", "M0 Pen for layer red", "G0 X1 Y1", "G0 X2 Y2"]
        job = Job(lines)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.waiting == "Pen for layer red"))
        time.sleep(0.2)
        self.assertNotEqual(job.state, "done")
        self.m.cont()
        self.assertTrue(wait_for(lambda: job.state == "done"))
        self.assertIn("M0 done", self.fake.executed)

    def test_host_prompt(self):
        for line in ("//action:prompt_begin Load the red pen", "//action:prompt_button Continue",
                     "//action:prompt_show"):
            self.fake.out.put(line)
        self.assertTrue(wait_for(lambda: self.prompts))
        self.assertEqual(self.prompts[0], {"message": "Load the red pen", "buttons": ["Continue"]})
        self.m.answer_prompt(0)
        self.assertTrue(wait_for(lambda: "M876 S0" in self.fake.received))

    def test_halt_fails_the_job(self):
        job = Job(drawing(3000))
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.done > 10))
        self.fake.out.put("Error:Printer halted. kill() called!")
        self.assertTrue(wait_for(lambda: job.state == "failed"))
        self.assertEqual(self.m.state, "halted")

    def test_board_restart_fails_the_job(self):
        job = Job(drawing(3000))
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.done > 10))
        self.fake.out.put("start")
        self.assertTrue(wait_for(lambda: job.state == "failed"))
        self.assertIn("restarted", job.error)

    def test_progress_uses_the_plan_times(self):
        lines = ["G0 X0", "G1 X10", "G1 X20", "G1 X30"]
        job = Job(lines, times=[0.0, 10.0, 20.0, 40.0])
        job.done = 3  # the third line ends 20 s into the plan's 40
        job.started = time.monotonic() - 20  # on schedule
        f, rem = job.progress()
        self.assertEqual(f, 0.75)
        self.assertAlmostEqual(rem, 20, delta=0.5)
        job.started = time.monotonic() - 40  # half as fast as planned
        self.assertAlmostEqual(job.progress()[1], 40, delta=0.5)


class RealBoardTests(unittest.TestCase):
    """What the Makelangelo Huge's firmware did in a trace of a plot that hung."""

    def make(self, **fake_kw):
        self.fake = FakeMarlin(**fake_kw)
        self.logs = []
        self.m = Marlin("FAKE", on_log=self.logs.append, opener=lambda port, baud: self.fake, boot_wait=0.5,
                        timeout=0.5)
        self.addCleanup(self.m.disconnect)
        self.m.connect()

    def test_waits_for_a_board_still_setting_up(self):
        # deaf for 1.5 s after it says it started: nothing may be sent before it answers M110
        self.make(deaf_for=1.5)
        self.assertTrue(wait_for(lambda: self.m.connected, 5), self.logs)
        self.assertEqual(self.fake.received[0], "M110 N0")
        self.assertEqual(len(self.fake.early), 0)
        job = Job(drawing(30), pen_up=UP, pen_down=DOWN)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.state == "done", 10), (job.done, self.logs[-5:]))
        self.assertFalse(any("Resending" in x for x in self.logs), self.logs)

    def test_board_that_never_answers(self):
        self.make(deaf_for=60)
        import plotter.marlin as pm
        old, pm.READY_WAIT = pm.READY_WAIT, 1.0
        self.addCleanup(setattr, pm, "READY_WAIT", old)
        self.assertTrue(wait_for(lambda: self.m.error, 5))
        self.assertIn("did not answer", self.m.error)
        self.assertEqual(self.m.state, "off")

    def test_lost_ok_mid_plot(self):
        self.make()
        self.assertTrue(wait_for(lambda: self.m.connected))
        n0 = self.m._next_n
        self.fake.lose_ok = {n0 + 10, n0 + 11, n0 + 40}
        job = Job(drawing(30), pen_up=UP, pen_down=DOWN)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.state == "done", 10), (job.done, self.logs[-5:]))
        self.assertEqual([c for c in self.fake.executed if c not in ("M115", "M876 P1")],
                         [clean(x) for x in drawing(30)])

    def test_last_oks_lost(self):
        # the hang in the trace: the board ran the last lines, but their "ok"s never came
        self.make()
        self.assertTrue(wait_for(lambda: self.m.connected))
        lines = drawing(5)
        n0 = self.m._next_n
        self.fake.lose_ok = {n0 + len(lines) - 2, n0 + len(lines) - 1}
        job = Job(lines, pen_up=UP, pen_down=DOWN)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.state == "done", 10), (job.done, len(lines), self.logs[-5:]))
        self.assertEqual(self.fake.executed[-len(lines):], [clean(x) for x in lines])

    def test_damaged_line_with_silent_repeats(self):
        # after one error the board ignores the out-of-order lines already on their way
        self.make()
        self.assertTrue(wait_for(lambda: self.m.connected))
        n0 = self.m._next_n
        self.fake.corrupt = {n0 + 3, n0 + 20}
        job = Job(drawing(40), pen_up=UP, pen_down=DOWN)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.state == "done", 10), (job.done, self.logs[-5:]))
        self.assertEqual([c for c in self.fake.executed if c not in ("M115", "M876 P1")],
                         [clean(x) for x in drawing(40)])


class PolargraphFirmwareTests(unittest.TestCase):
    """The Makelangelo's own Marlin (2.1.x-polargraph), and what its serial.log showed: lines lost without a
    word, the pen-up at the end of a plot among them."""

    def make(self, timeout=0.5, **fake_kw):
        self.fake = FakeMarlin(**fake_kw)
        self.logs = []
        self.m = Marlin("FAKE", on_log=self.logs.append, opener=lambda port, baud: self.fake, boot_wait=0.5,
                        timeout=timeout)
        self.addCleanup(self.m.disconnect)
        self.m.connect()
        self.assertTrue(wait_for(lambda: self.m.connected), self.logs)
        self.assertTrue(wait_for(lambda: "M876 P1" in self.fake.executed))

    def plotted(self):
        return [c for c in self.fake.executed if c not in ("M115", "M876 P1")]

    def test_last_lines_lost_are_sent_again(self):
        # serial.log: the last moves and the pen-up never reached the board, yet the plot was "finished"
        self.make()
        lines = drawing(5)
        n0 = self.m._next_n
        self.fake.swallow = {n0 + len(lines) - 3, n0 + len(lines) - 2, n0 + len(lines) - 1}
        job = Job(lines, pen_up=UP, pen_down=DOWN)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.state == "done", 10), (job.done, self.logs[-5:]))
        self.assertEqual(self.plotted(), [clean(x) for x in lines])
        self.assertEqual(self.fake.executed[-1], UP)  # the pen is up at the end
        self.assertTrue(any("sending line" in x for x in self.logs), self.logs)

    def test_single_line_lost_is_run_once(self):
        # a lone manual line lost: nothing follows it to show it is missing
        self.make()
        n0 = self.m._next_n
        self.fake.swallow = {n0}
        self.m.send_lines(["G0 X1 Y2"])
        self.assertTrue(wait_for(lambda: "G0 X1 Y2" in self.fake.executed, 5), self.logs)
        time.sleep(1.2)  # long enough for another timeout: nothing more may run
        self.assertEqual(self.plotted(), ["G0 X1 Y2"])

    def test_lost_ok_runs_nothing_twice(self):
        # the board ran the line and its "ok" was lost: sending it again must not run it twice
        self.make()
        lines = drawing(5)
        n0 = self.m._next_n
        self.fake.lose_ok = {n0 + 3, n0 + len(lines) - 1}
        job = Job(lines, pen_up=UP, pen_down=DOWN)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.state == "done", 10), (job.done, self.logs[-5:]))
        time.sleep(1.2)
        self.assertEqual(self.plotted(), [clean(x) for x in lines])

    def test_timeout_counts_from_the_send_not_the_last_word(self):
        # serial.log: N3 was sent 3.5 s after the board last spoke, and sent again 0.8 s later
        self.make(timeout=1.0, servo_block=True)
        self.fake.out.put("echo:chatter")  # the board's last word, then nothing
        time.sleep(1.4)
        self.m.send_lines(["M280 P0 S90 T500"])  # answered 0.5 s after it is sent
        self.assertTrue(wait_for(lambda: "M280 P0 S90 T500" in self.fake.executed, 2))
        time.sleep(0.8)
        self.assertFalse(any("No answer" in x for x in self.logs), self.logs)

    def test_no_resend_after_halt(self):
        self.make()
        n0 = self.m._next_n
        self.fake.swallow = {n0}
        self.m.send_lines(["G0 X1 Y2"])
        self.m.emergency_stop()
        time.sleep(1.2)
        self.assertNotIn(f"N{n0} G0 X1 Y2*{checksum(f'N{n0} G0 X1 Y2')}",
                         self.fake.received[self.fake.received.index("M112") + 1:])

    def test_slow_pen_move_is_not_taken_for_a_lost_line(self):
        # M280 T<ms> holds the board without a word for longer than the timeout
        self.make(servo_block=True)
        slow_up, slow_down = "M280 P0 S90 T800", "M280 P0 S25 T800"
        lines = ["G28 X Y", slow_up, "G0 X1 Y1 F3000", slow_down, "G1 X1 Y9 F3000", slow_up]
        job = Job(lines, pen_up=slow_up, pen_down=slow_down)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.state == "done", 15), (job.done, self.logs[-5:]))
        self.assertEqual(self.plotted(), [clean(x) for x in lines])
        self.assertFalse(any("No answer" in x for x in self.logs), self.logs)

    def test_burst_after_error_is_thrown_away_and_sent_again(self):
        # gcode_line_error empties the receive buffer: the lines behind the bad one are gone
        self.make(servo_block=True)
        n0 = self.m._next_n
        self.fake.corrupt = {n0 + 2, n0 + 9}
        lines = drawing(10)
        job = Job(lines, pen_up=UP, pen_down=DOWN)
        self.m.start_job(job)
        self.assertTrue(wait_for(lambda: job.state == "done", 20), (job.done, self.logs[-5:]))
        self.assertEqual(self.plotted(), [clean(x) for x in lines])


class OpenTests(unittest.TestCase):
    def test_port_that_cannot_open(self):
        logs = []

        def fail(port, baud):
            raise OSError("no such port")
        m = Marlin("/dev/none", on_log=logs.append, opener=fail)
        m.connect()
        self.assertTrue(wait_for(lambda: m.state == "off" and m.error))
        self.assertIn("no such port", m.error)


if __name__ == "__main__":
    unittest.main()
