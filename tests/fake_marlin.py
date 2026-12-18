"""A pretend Marlin board on a pretend serial port, for the tests.

It checks each line's number and checksum as Marlin does, answers "ok", asks for a resend when a line is
damaged or out of order, holds on M0 until M108, and can be told to drop or damage lines.
"""
import queue
import re
import threading
import time

from plotter.marlin import checksum


class FakeMarlin:
    def __init__(self, port="FAKE", baud=250000, boot=("start", "echo:Marlin 2.1 polargraph"), deaf_for=0.0):
        self.port, self.baud = port, baud
        self.out = queue.Queue()
        self.executed = []        # commands accepted, in order, without N and checksum
        self.received = []        # raw lines as written
        self.last_n = 0
        self.corrupt = set()      # line numbers to damage once, as if noise hit them
        self.swallow = set()      # line numbers to lose once, with no answer at all
        self.waiting_m0 = False
        self.held = []            # lines read while M0 waits: answered once it ends
        self.max_unanswered = 0
        self.unanswered = 0
        self.closed = False
        self.split = False        # hand replies out a byte at a time, as a real port can on a timeout
        self.lose_ok = set()      # line numbers run without their "ok" reaching the host
        self.silent = False       # after a line-number error: drop further out-of-order lines without a word
        # After a reset the real board reads nothing until its SD card is set up: it then answers the first
        # line it got and has lost the rest.
        self.deaf_until = time.monotonic() + deaf_for
        self.early = []
        self._pending = b""
        self.lock = threading.Lock()
        for line in boot:
            self.out.put(line)

    # serial.Serial's interface, the part the sender uses
    def readline(self):
        if self.early and time.monotonic() >= self.deaf_until:
            with self.lock:
                first, self.early = self.early[0], []
                self._line(first)
        if not self._pending:
            try:
                line = self.out.get(timeout=0.02)
            except queue.Empty:
                return b""
            if line == "ok":
                with self.lock:
                    self.unanswered -= 1
            self._pending = (line + "\n").encode()
        n = 1 if self.split else len(self._pending)
        out, self._pending = self._pending[:n], self._pending[n:]
        return out

    def write(self, data):
        with self.lock:
            for line in data.decode().splitlines():
                if time.monotonic() < self.deaf_until:
                    self.received.append(line)
                    self.early.append(line)
                    continue
                self._line(line)
        return len(data)

    def close(self):
        self.closed = True

    def ok(self):
        self.out.put("ok")

    def _line(self, raw):
        self.received.append(raw)
        self.unanswered += 1
        self.max_unanswered = max(self.max_unanswered, self.unanswered)
        m = re.match(r"N(\d+) (.*)\*(\d+)$", raw)
        if m:
            n = int(m.group(1))
            if n in self.swallow:
                self.swallow.discard(n)
                self.unanswered -= 1
                return
            body = raw[:raw.rindex("*")]
            if n in self.corrupt:
                self.corrupt.discard(n)
                bad = True
            else:
                bad = checksum(body) != int(m.group(3))
            if bad:
                self.out.put(f"Error:checksum mismatch, Last Line: {self.last_n}")
                self.out.put(f"Resend: {self.last_n + 1}")
                self.ok()
                return
            if n != self.last_n + 1:
                if self.silent:  # as the real board did: one error, then nothing for repeats
                    self.unanswered -= 1
                    return
                self.silent = True
                self.out.put(f"Error:Line Number is not Last Line Number+1, Last Line: {self.last_n}")
                self.out.put(f"Resend: {self.last_n + 1}")
                self.ok()
                return
            self.silent = False
            self.last_n = n
            if n in self.lose_ok:
                self.lose_ok.discard(n)
                self.executed.append(m.group(2))
                self.unanswered -= 1
                return
            cmd = m.group(2)
        else:
            cmd = raw.strip()
            if cmd.startswith("M110"):
                mm = re.search(r"N(\d+)", cmd)
                self.last_n = int(mm.group(1)) if mm else 0
                self.ok()
                return
            if cmd == "M108":  # the emergency parser: ends an M0 at once
                if self.waiting_m0:
                    self.waiting_m0 = False
                    self.executed.append("M0 done")
                    for _ in self.held:
                        self.ok()
                    self.held = []
                self.ok()
                return
        if self.waiting_m0:
            self.held.append(cmd)
            self.executed.append(cmd)
            return
        self.executed.append(cmd)
        if re.match(r"M0?[01]\b", cmd):
            self.waiting_m0 = True
            self.held.append(cmd)
            return
        if cmd.startswith("M115"):
            self.out.put("FIRMWARE_NAME:Marlin 2.1 (polargraph) MACHINE_TYPE:Makelangelo")
        self.ok()
