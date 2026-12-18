"""Measure how many lines the plotter loses, with nothing that moves it (M400 only).

Usage (PolarDraw disconnected first, so the port is free):
    .venv/bin/python tools/serial_check.py /dev/cu.usbmodem1101 [--dtr-off]

Runs three rounds of 100 lines: one line at a time, 4 in flight, then one at a time with a 2 s pause
before each of 10 lines (as after an idle moment). For each it counts lines the board never got.
"""
import re
import sys
import time

import serial


def checksum(text):
    c = 0
    for ch in text.encode():
        c ^= ch
    return c


def numbered(n, text):
    body = f"N{n} {text}"
    return f"{body}*{checksum(body)}\n".encode()


class Board:
    def __init__(self, port, dtr_off):
        self.ser = serial.Serial()
        self.ser.port, self.ser.baudrate, self.ser.timeout = port, 250000, 0.05
        if dtr_off:
            self.ser.dtr = False
        self.ser.open()
        self.buf = b""
        self.t0 = time.monotonic()

    def lines(self, wait):
        end = time.monotonic() + wait
        out = []
        while time.monotonic() < end:
            self.buf += self.ser.read(256)
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                line = line.decode("ascii", "replace").strip()
                if line:
                    out.append(line)
            if out and wait == 0:
                break
        return out

    def boot(self):
        print("waiting for the board to start…")
        quiet = time.monotonic()
        end = time.monotonic() + 8
        while time.monotonic() < end:
            got = self.lines(0.2)
            if got:
                quiet = time.monotonic()
            elif time.monotonic() - quiet > 3:
                break
        self.ser.write(b"M110 N0\n")
        for _ in range(100):
            if any(x.startswith("ok") for x in self.lines(0.2)):
                return
        sys.exit("no answer to M110: wrong port, or the board is not ready")


def run(board, n0, count, window, pause=0.0, label=""):
    """Send count M400 lines numbered from n0, window at a time. Returns (next n, lost, errors)."""
    lost = errors = 0
    nxt, acked, last = n0, n0 - 1, n0 + count - 1
    inflight = 0
    start = time.monotonic()
    while acked < last:
        while inflight < window and nxt <= last:
            if pause:
                time.sleep(pause)
            board.ser.write(numbered(nxt, "M400"))
            nxt += 1
            inflight += 1
        heard = board.lines(3.0)
        if not heard:  # 3 s of silence: the board lost a line, or its ok
            lost += 1
            nxt, inflight = acked + 1, 0
            continue
        for x in heard:
            if x.startswith("ok"):
                if inflight:
                    inflight -= 1
                    acked += 1
            elif x.startswith("Resend"):
                errors += 1
                acked = int(re.search(r"\d+", x).group()) - 1
                nxt, inflight = acked + 1, 0
                board.lines(0.3)  # its ok, answering no line
            elif x.startswith("Error"):
                pass
            elif not x.startswith("echo:busy"):
                print("   <", x)
    print(f"{label:<28} {count} lines: {lost} lost without a word, {errors} resend requests, "
          f"{time.monotonic() - start:.1f} s")
    return last + 1, lost, errors


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    b = Board(sys.argv[1], "--dtr-off" in sys.argv)
    b.boot()
    n = 1
    n, *_ = run(b, n, 100, 1, label="one at a time")
    n, *_ = run(b, n, 100, 4, label="4 in flight")
    n, *_ = run(b, n, 10, 1, pause=2.0, label="one at a time, 2 s apart")
    b.ser.close()


if __name__ == "__main__":
    main()
