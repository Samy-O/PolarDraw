"""Stream G-code to Marlin over a serial port, as the Makelangelo software does.

Every line goes out numbered and checksummed (N12 G1 X3*57), so the firmware can ask for a line again
("Resend: 12") when one arrives damaged. Marlin answers each line it reads with "ok". A few lines are
kept in flight at once, within the firmware's 128-byte receive buffer, so its planner never runs dry
on short segments, and so a line the board loses without a word is noticed at once: the next one has the
wrong number, and the board asks for the lost one again.

Callbacks (on_log, on_status, on_prompt) run on the reader thread: the GUI must hand them over to its own.
"""
import collections
import re
import sys
import threading
import time

BAUD = 250000
RX_BUFFER = 127       # bytes Marlin can take without an "ok": its 128-byte receive buffer, less one
MAX_IN_FLIGHT = 4     # lines sent and not yet answered; Marlin's BUFSIZE is 4
RESEND_GAP = 0.05     # seconds of quiet after a resend request before sending again
TIMEOUT = 4.0         # seconds without a word from the firmware, with lines in flight, before sending them again.
                      # While it works on a long command it says "echo:busy: processing" every 2 s.
BOOT_WAIT = 6.0       # opening the port resets the board: how long to wait for it to start
READY_WAIT = 20.0     # then how long to wait for its first "ok": it reads nothing until its SD card is set up
HISTORY = 1000        # numbered lines kept for resend requests

def checksum(text):
    c = 0
    for ch in text.encode("ascii", "replace"):
        c ^= ch
    return c


def clean(line):
    """A G-code line as Marlin should get it: no comment, no line number or checksum of its own."""
    line = line.split(";", 1)[0].split("*", 1)[0].strip()
    line = re.sub(r"^N\d+\s*", "", line, flags=re.I)
    return line


def numbered(n, text):
    body = f"N{n} {text}"
    return f"{body}*{checksum(body)}\n".encode("ascii", "replace")


def list_ports():
    """Serial ports, likeliest plotter first: [{"device", "label"}]."""
    try:
        from serial.tools import list_ports as lp
    except ImportError:
        return []
    out = []
    for p in lp.comports():
        dev = p.device
        if dev.startswith("/dev/tty.") or "Bluetooth" in dev:
            continue  # macOS lists each port twice: keep the /dev/cu. one, which does not wait for a carrier
        label = p.description if p.description and p.description != "n/a" else dev
        usb = p.vid is not None
        if sys.platform == "darwin" and not usb:
            continue  # Bluetooth headphones and the debug console: a plotter is on USB
        out.append({"device": dev, "label": f"{dev} · {label}" if label != dev else dev, "usb": usb})
    out.sort(key=lambda p: (not p["usb"], p["device"]))
    return [{"device": p["device"], "label": p["label"]} for p in out]


class Job:
    def __init__(self, lines, times=None, name="", pen_up="", pen_down=""):
        # keep the estimates aligned with the lines that are actually sent
        kept, kept_t = [], []
        for i, raw in enumerate(lines):
            c = clean(raw)
            if c:
                kept.append(c)
                kept_t.append(times[i] if times and i < len(times) else None)
        self.lines = kept
        self.times = kept_t if times else None
        self.total_seconds = (times[-1] if times else None) or None
        self.name = name
        self.pen_up, self.pen_down = clean(pen_up), clean(pen_down)
        self.next = 0              # index of the next line to hand to the sender
        self.done = 0              # lines the firmware has answered
        self.state = "running"     # running, pausing, paused, stopping, done, stopped, failed
        self.started = time.monotonic()
        self.paused_for = 0.0
        self.paused_at = None
        self.pen_down_now = False  # the last pen command handed out was pen down
        self.last_xy = None        # the last X Y position handed out (machine coordinates)
        self.last_f = None
        self.waiting = None        # message of an M0/M1 the firmware is waiting on
        self.error = None

    def track(self, line):
        """Follow what the job has handed out, to put things back after a pause."""
        u = line.upper()
        if self.pen_up and u == self.pen_up.upper():
            self.pen_down_now = False
        elif self.pen_down and u == self.pen_down.upper():
            self.pen_down_now = True
        if re.match(r"G0?[01]\b", u):
            mx, my = re.search(r"X\s*([-+]?\d*\.?\d+)", u), re.search(r"Y\s*([-+]?\d*\.?\d+)", u)
            mf = re.search(r"F\s*(\d*\.?\d+)", u)
            if mx or my:
                x, y = self.last_xy or (0.0, 0.0)
                self.last_xy = (float(mx.group(1)) if mx else x, float(my.group(1)) if my else y)
            if mf:
                self.last_f = float(mf.group(1))

    def elapsed(self):
        now = self.paused_at or time.monotonic()
        return now - self.started - self.paused_for

    def progress(self):
        n = len(self.lines)
        f = self.done / n if n else 1.0
        remaining = None
        if self.times and self.total_seconds and self.done:
            t = self.times[min(self.done, n) - 1] or 0.0
            planned_f = t / self.total_seconds
            remaining = max(self.total_seconds - t, 0.0)
            el = self.elapsed()
            if planned_f > 0.02 and t > 0:  # scale the plan by how fast the machine really goes
                remaining *= el / t
        elif self.done and f > 0.02:
            el = self.elapsed()
            remaining = el / f - el
        return f, remaining


class Marlin:
    def __init__(self, port, baud=BAUD, on_log=None, on_status=None, on_prompt=None, opener=None,
                 max_in_flight=MAX_IN_FLIGHT, rx_buffer=RX_BUFFER, timeout=TIMEOUT, boot_wait=BOOT_WAIT,
                 trace_path=None):
        self.port, self.baud = port, int(baud)
        self.on_log = on_log or (lambda msg: None)
        self.on_status = on_status or (lambda st: None)
        self.on_prompt = on_prompt or (lambda p: None)
        self.opener = opener
        self.max_in_flight, self.rx_buffer = max_in_flight, rx_buffer
        self.timeout, self.boot_wait = timeout, boot_wait
        self.ser = None
        self.state = "off"          # off, opening, ready, halted, lost
        self.error = None
        self.firmware = ""
        self.job = None
        self._lock = threading.RLock()
        self._manual = collections.deque()   # lines waiting to go out, before the job's
        self._history = {}                    # line number -> bytes sent
        self._next_n = 1                      # number for the next new line
        self._send_n = 1                      # number of the next line to transmit (goes back on a resend)
        self._job_index = {}                  # line number -> index in the job
        self._in_flight = collections.deque()  # [n or None, bytes] of lines sent and not yet answered
        self._skip_ok = 0         # "ok"s still to come that answer no line in flight: those after a resend request
        self._careful = False     # one line at a time, after a resend request, until the firmware answers
        self._hold_until = 0.0    # after a resend request, send nothing before this time (RESEND_GAP)
        self._last_heard = time.monotonic()
        self._closing = False
        self._last_progress = 0.0
        self._prompt = None
        self._thread = None
        self._partial = b""       # the start of a line whose end has not arrived yet
        self.trace_path = trace_path  # a file to write every line sent and received to, for debugging
        self._trace_file = None
        self._t0 = time.monotonic()

    # ---------- connection ----------
    def connect(self):
        self._closing = False
        self.state = "opening"
        self.error = None
        self._push()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def disconnect(self):
        self._closing = True
        ser = self.ser
        if ser:
            try:
                ser.close()
            except Exception:
                pass
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(2)
        self.state = "off"

    @property
    def connected(self):
        return self.state == "ready"

    def _open(self):
        if self.opener:
            return self.opener(self.port, self.baud)
        import serial
        return serial.Serial(self.port, self.baud, timeout=0.1, write_timeout=5)

    def _run(self):
        try:
            self.on_log(f"Opening {self.port} at {self.baud} baud…")
            self._open_trace()
            self._partial = b""
            self.ser = self._open()
        except Exception as e:
            self.error = f"Could not open {self.port}: {e}"
            self.on_log(self.error)
            self.state = "off"
            self._push()
            return
        try:
            self._boot()
            if self._closing:
                return
            if not self._handshake():
                return
            self.state = "ready"
            self.on_log("Connected.")
            self._push()
            # who is there, and tell Marlin that this host answers its prompts (M0, pen changes)
            self.send_lines(["M115", "M876 P1"])
            self._read_loop()
        except Exception as e:
            if not self._closing:
                self.error = f"Connection lost: {e}"
                self.on_log(self.error)
                self.state = "lost"
                self._fail_job("The connection was lost.")
                self._push()
        finally:
            try:
                self.ser.close()
            except Exception:
                pass
            if self._trace_file:
                self._trace_file.close()
                self._trace_file = None

    def _boot(self):
        """Wait for the board to start after the port opened (it resets), then for a quiet moment."""
        end = time.monotonic() + self.boot_wait
        quiet_since = time.monotonic()
        heard = False
        while time.monotonic() < end and not self._closing:
            line = self._readline()
            if line:
                heard = True
                quiet_since = time.monotonic()
                self._note(line)
                if line.startswith("FIRMWARE_NAME"):
                    self.firmware = line
            elif heard and time.monotonic() - quiet_since > 0.6:
                return
            elif not heard and time.monotonic() - quiet_since > 2.5:
                return  # a board that does not reset on open says nothing: go on

    def _handshake(self):
        """Start the line numbers again with M110 N0, and wait for the firmware to answer it before sending
        anything else. After a reset it reads nothing until it has set up its SD card, a few seconds after it
        says it started: lines sent before then are lost without an answer."""
        with self._lock:
            self._history.clear()
            self._job_index.clear()
            self._in_flight.clear()
            self._manual.clear()
            self._next_n = self._send_n = 1
            self._skip_ok = 0
            self._careful = False
            self._hold_until = 0.0
            self._write(b"M110 N0\n")
        end = time.monotonic() + READY_WAIT
        while time.monotonic() < end and not self._closing:
            line = self._readline()
            if not line:
                continue
            if line.lower().startswith("ok"):
                self._last_heard = time.monotonic()
                return True
            if line.startswith("FIRMWARE_NAME"):
                self.firmware = line
            self._note(line)
        if not self._closing:
            self.error = (f"The plotter on {self.port} did not answer. Check that it is on, and that the baud "
                          f"rate is the firmware's ({BAUD} for a Makelangelo).")
            self.on_log(self.error)
            self.state = "off"
            self._push()
        return False

    def _readline(self):
        """One whole line from the firmware, or "" while there is none yet. On a timeout, readline() returns
        what has arrived so far: keep it until the rest of its line comes, or an "ok" cut in two is lost and
        the plot stalls until the timeout sends the lines again."""
        raw = self.ser.readline()
        if not raw:
            return ""
        self._partial += raw
        if not self._partial.endswith(b"\n"):
            return ""
        raw, self._partial = self._partial, b""
        line = raw.decode("ascii", "replace").strip()
        self._trace("<", line)
        return line

    def _write(self, data):
        self.ser.write(data)
        self._trace(">", data.decode("ascii", "replace").strip())

    def _open_trace(self):
        if not self.trace_path:
            return
        try:
            self._trace_file = open(self.trace_path, "w", encoding="utf-8", buffering=1)
            self._t0 = time.monotonic()
            self._trace_file.write(f"# {time.strftime('%Y-%m-%d %H:%M:%S')} {self.port} {self.baud} baud\n")
        except OSError as e:
            self.on_log(f"No serial trace: {e}")
            self._trace_file = None

    def _trace(self, way, line):
        f = self._trace_file
        if f and line:
            try:
                f.write(f"{time.monotonic() - self._t0:10.3f} {way} {line}\n")
            except (OSError, ValueError):
                pass

    def _read_loop(self):
        while not self._closing:
            line = self._readline()
            now = time.monotonic()
            if line:
                self._last_heard = now
                self._handle(line)
            elif self._hold_until and now >= self._hold_until:
                with self._lock:
                    self._hold_until = 0.0
                    self._pump()
            elif self.state == "ready" and self._in_flight and now - self._last_heard > self._patience():
                self._on_timeout()
            self._maybe_progress()

    # ---------- what the firmware says ----------
    def _handle(self, line):
        low = line.lower()
        if low.startswith("ok"):
            self._on_ok()
        elif low.startswith("resend:") or low.startswith("rs "):
            m = re.search(r"(\d+)", line)
            if m:
                self._on_resend(int(m.group(1)))
        elif low.startswith("error:"):
            self.on_log("Firmware: " + line)
            if "halted" in low or "kill" in low:
                self._halted(line)
        elif low.startswith("!!"):
            self._halted(line)
        elif low.startswith("echo:busy"):
            pass  # a long move or homing: it is still alive
        elif line.startswith("//action:"):
            self._on_action(line[len("//action:"):].strip())
        elif low == "start":
            self._on_board_reset()
        else:
            if line.startswith("FIRMWARE_NAME"):
                self.firmware = line
            self._note(line)

    def _note(self, line):
        if line and not line.lower().startswith(("echo:busy", "wait", "cap:")):
            self.on_log("< " + line)

    def _on_ok(self):
        with self._lock:
            if self._skip_ok:
                self._skip_ok -= 1  # the "ok" that follows a resend request answers no line
            elif self._in_flight:
                n, _ = self._in_flight.popleft()
                self._careful = False
                if n is not None:
                    self._answered(n)
            self._pump()

    def _answered(self, n):
        j = self.job
        i = self._job_index.pop(n, None)
        if j and i is not None:
            j.done = max(j.done, i + 1)
            if j.waiting and re.match(r"M[01]\b", j.lines[i].upper()):
                j.waiting = None
                self._push()
        for k in [k for k in self._history if k < n - HISTORY]:
            del self._history[k]

    def _settle(self):
        """Once everything sent is answered: a pausing plot is paused, a stopping one stopped, a finished one done."""
        j = self.job
        if not j or self._in_flight or self._manual or self._send_n < self._next_n:
            return
        if j.state == "pausing":
            j.state = "paused"
            j.paused_at = time.monotonic()
            self.on_log("Paused.")
        elif j.state == "stopping":
            j.state = "stopped"
            self.on_log("Stopped.")
        elif j.state == "running" and j.next >= len(j.lines):
            j.state = "done"
            j.done = len(j.lines)
            self.on_log(f"Plot finished in {fmt_duration(j.elapsed())}.")
        else:
            return
        self._push()

    def _on_resend(self, n):
        """Marlin asks for line n again. It has dropped what it had read after it, without answering, and
        will send one "ok" that answers nothing. Send again from n, one line at a time until it answers."""
        with self._lock:
            if n not in self._history and n != self._next_n:
                self.on_log(f"The firmware asked for line {n} again, which is no longer kept. Stop the plot and "
                            "start it again.")
                return
            self.on_log(f"Resending from line {n}.")
            self._in_flight.clear()
            self._skip_ok = 1
            self._careful = True
            self._send_n = n
            self._hold_until = time.monotonic() + RESEND_GAP  # the reader thread sends it once the gap is over

    def _patience(self):
        """How long to wait for a word with lines in flight. On a polargraph, M280 with T<ms> moves the pen
        slowly and reads nothing meanwhile: allow for the slowest such line in flight."""
        extra = 0.0
        with self._lock:
            sent = [self._history.get(n) for n, _ in self._in_flight if n is not None]
        for data in sent:
            if data and data.find(b" M280 ") >= 0:
                m = re.search(rb" T(\d+)", data)
                if m:
                    extra = max(extra, min(int(m.group(1)), 10000) / 1000)
        return self.timeout + extra

    def _on_timeout(self):
        """Nothing heard for a while with lines in flight: the firmware lost a line, or lost its "ok".
        Send the oldest line again, under its own number. If the firmware never got it, it runs it now. If
        it did, the number is a repeat: it refuses it, runs nothing twice, and asks for the line it wants.
        (Counting the line as answered instead loses it for good when no later line follows: the pen-up
        at the end of a plot, the plot reported finished.)"""
        with self._lock:
            self._last_heard = time.monotonic()
            self._skip_ok = 0
            n, _ = self._in_flight[0]
            if n is None or n not in self._history:
                self._in_flight.popleft()  # a raw line (M108, M876): it cannot be asked for again
                self.on_log(f"No answer for {self.timeout:g} s: going on.")
                self._trace("!", "no answer: going on")
            else:
                self.on_log(f"No answer for {self.timeout:g} s: sending line {n} again.")
                self._trace("!", f"no answer: sending N{n} again")
                self._in_flight.clear()
                self._careful = True
                self._send_n = n
            self._pump()

    def _halted(self, line):
        self.state = "halted"
        self.error = "The firmware halted (" + line + "). Reset the plotter, then connect again."
        self.on_log(self.error)
        self._fail_job("The firmware halted.")
        self._push()

    def _on_board_reset(self):
        """The board restarted (its reset button, or a power dip): line numbers start again."""
        self.on_log("The plotter restarted.")
        self._fail_job("The plotter restarted during the plot.")
        self.state = "opening"
        self._push()
        self._boot()
        if self._handshake():
            self.state = "ready"
            self.on_log("Connected again.")
            self._push()

    def _on_action(self, action):
        if action.startswith("prompt_begin"):
            self._prompt = {"message": action[len("prompt_begin"):].strip(), "buttons": []}
        elif action.startswith(("prompt_button", "prompt_choice")) and self._prompt is not None:
            self._prompt["buttons"].append(action.split(" ", 1)[1].strip() if " " in action else "Continue")
        elif action.startswith("prompt_show") and self._prompt is not None:
            if not self._prompt["buttons"]:
                self._prompt["buttons"] = ["Continue"]
            self.on_prompt(dict(self._prompt))
        elif action.startswith("prompt_end"):
            self._prompt = None
            self.on_prompt(None)
        elif action in ("pause", "paused"):
            self.on_log("The plotter's menu paused the plot.")
        elif action in ("resume", "resumed"):
            self.on_log("The plotter's menu resumed the plot.")
        elif action == "cancel":
            self.on_log("The plotter's menu cancelled the plot.")
            self.stop()
        else:
            self.on_log("Action: " + action)

    # ---------- sending ----------
    def _raw(self, data, expect_ok):
        """Write a line as is, outside the numbering. expect_ok: Marlin will answer it with "ok"."""
        if expect_ok:
            self._in_flight.append([None, len(data)])
        self._write(data)

    def _take(self):
        """The next new line to send: manual lines first, then the job's."""
        if self._manual:
            return self._manual.popleft(), None
        j = self.job
        if j and j.state == "running" and j.next < len(j.lines):
            i = j.next
            j.next += 1
            line = j.lines[i]
            j.track(line)
            if re.match(r"M[01]\b", line.upper()):
                j.waiting = line[2:].strip() or "Press Continue"
                self._push()
            return line, i
        return None, None

    def _pump(self):
        """Send what fits in the firmware's buffer."""
        if self.state != "ready" or not self.ser:
            return
        with self._lock:
            if self._hold_until:
                return  # a resend request was just made: _read_loop sends once the gap is over
            while len(self._in_flight) < (1 if self._careful else self.max_in_flight):
                if self._send_n < self._next_n:
                    n = self._send_n
                    data = self._history.get(n)
                    if data is None:
                        self._send_n += 1
                        continue
                else:
                    line, idx = self._take()
                    if line is None:
                        break
                    n = self._next_n
                    data = numbered(n, line)
                    self._history[n] = data
                    if idx is not None:
                        self._job_index[n] = idx
                    self._next_n += 1
                used = sum(b for _, b in self._in_flight)
                if self._in_flight and used + len(data) > self.rx_buffer:
                    break  # numbered and kept: it goes out after the next ok
                if not self._in_flight:
                    self._last_heard = time.monotonic()  # the wait for its answer starts now, not at the last word
                self._in_flight.append([n, len(data)])
                self._send_n = n + 1
                self._write(data)
            self._settle()

    def send_lines(self, lines):
        """Manual commands. Refused while a plot runs; allowed while it is paused."""
        lines = [c for c in (clean(x) for x in lines) if c]
        if not lines:
            return
        if self.state != "ready":
            raise RuntimeError("Connect to the plotter first.")
        j = self.job
        if j and j.state in ("running", "pausing", "stopping"):
            raise RuntimeError("A plot is running. Pause it first.")
        with self._lock:
            self._manual.extend(lines)
            self._pump()

    # ---------- the job ----------
    def start_job(self, job):
        if self.state != "ready":
            raise RuntimeError("Connect to the plotter first.")
        if self.job and self.job.state in ("running", "pausing", "paused", "stopping"):
            raise RuntimeError("A plot is already running.")
        with self._lock:
            self.job = job
            self.on_log(f"Plotting {job.name or 'the drawing'}: {len(job.lines):,} lines.")
            self._push()
            self._pump()

    def pause(self):
        j = self._need_job(("running",))
        with self._lock:
            j.state = "pausing"
            self.on_log("Pausing: finishing the moves already sent…")
            if j.pen_up:
                self._manual.append(j.pen_up)
            self._push()
            self._pump()

    def resume(self):
        j = self._need_job(("paused",))
        with self._lock:
            back = []
            if j.pen_up:
                back.append(j.pen_up)
            if j.last_xy:  # where the plot was, in case the pen was moved while paused
                f = f" F{j.last_f:g}" if j.last_f else ""
                back.append(f"G0 X{j.last_xy[0]:g} Y{j.last_xy[1]:g}{f}")
            if j.pen_down_now and j.pen_down:
                back.append(j.pen_down)
            self._manual.extend(back)
            j.paused_for += time.monotonic() - (j.paused_at or time.monotonic())
            j.paused_at = None
            j.state = "running"
            self.on_log("Resumed.")
            self._push()
            self._pump()

    def stop(self):
        j = self.job
        if not j or j.state not in ("running", "pausing", "paused"):
            return
        with self._lock:
            was_paused = j.state == "paused"
            j.next = len(j.lines)
            j.waiting = None
            j.state = "stopping"
            if j.pen_up:
                self._manual.append(j.pen_up)
            self.on_log("Stopping: the moves already sent finish first.")
            self._push()
            if was_paused or not self._in_flight:
                self._pump()

    def quick_stop(self, pen_up=""):
        """Stop drawing and moving now, and stay connected. M410 empties the firmware's planner at once: its
        emergency parser acts on it as it arrives. The few lines already in its command queue would still move
        the pen, so a second M410 follows them, then the pen lifts. A plot stops for good, as with stop()."""
        if self.state != "ready":
            raise RuntimeError("Connect to the plotter first.")
        with self._lock:
            self._manual.clear()
            j = self.job
            if j and j.state in ("running", "pausing", "paused", "stopping"):
                if j.waiting:
                    self._raw(b"M108\n", expect_ok=True)  # ends an M0, which would hold the M410 that follows
                j.next = len(j.lines)
                j.waiting = None
                j.state = "stopping"
            self._raw(b"M410\n", expect_ok=True)
            # numbered lines not answered yet, or not sent yet: if they go (again), they only stop
            first = min((n for n, _ in self._in_flight if n is not None), default=self._send_n)
            for n in range(first, self._next_n):
                if n in self._history:
                    self._history[n] = numbered(n, "M410")
            self._manual.append("M410")
            pen = clean(pen_up or (j.pen_up if j else ""))
            if pen:
                self._manual.append(pen)
            self.on_log("Stopped moving.")
            self._push()
            self._pump()

    def cont(self):
        """Continue after an M0/M1 pause (a pen change): M108, which Marlin's emergency parser takes at once."""
        if self.state != "ready":
            raise RuntimeError("Connect to the plotter first.")
        with self._lock:
            self._raw(b"M108\n", expect_ok=True)
            if self.job:
                self.job.waiting = None
            self._push()

    def answer_prompt(self, choice):
        if self.state != "ready":
            raise RuntimeError("Connect to the plotter first.")
        with self._lock:
            self._raw(f"M876 S{int(choice)}\n".encode(), expect_ok=True)
            self._prompt = None
            if self.job:
                self.job.waiting = None
            self._push()

    def emergency_stop(self):
        """M112: the firmware stops everything at once and halts until it is reset."""
        if not self.ser:
            return
        with self._lock:
            for _ in range(3):
                try:
                    self._write(b"M112\n")
                except Exception:
                    pass
            self._manual.clear()
        self._halted("emergency stop")

    def _need_job(self, states):
        j = self.job
        if not j or j.state not in states:
            raise RuntimeError("No plot to " + ("pause." if "running" in states else "resume."))
        return j

    def _fail_job(self, why):
        j = self.job
        with self._lock:
            self._manual.clear()
            if j and j.state in ("running", "pausing", "paused", "stopping"):
                j.state = "failed"
                j.error = why
                self.on_log("Plot stopped: " + why)

    # ---------- status ----------
    def status(self):
        st = {"state": self.state, "port": self.port, "error": self.error, "firmware": self.firmware}
        j = self.job
        if j:
            f, rem = j.progress()
            st["job"] = {"name": j.name, "state": j.state, "pct": round(100 * f, 1), "remaining": rem,
                         "elapsed": j.elapsed(), "waiting": j.waiting, "error": j.error,
                         "lines": len(j.lines), "done": j.done, "pos": j.last_xy}
        return st

    def _push(self):
        self.on_status(self.status())

    def _maybe_progress(self):
        j = self.job
        now = time.monotonic()
        if j and j.state in ("running", "pausing", "stopping") and now - self._last_progress > 0.25:
            self._last_progress = now
            self._push()


def fmt_duration(sec):
    sec = int(round(sec))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h} h {m:02d} min" if h else f"{m} min {s:02d} s" if m else f"{s} s"
