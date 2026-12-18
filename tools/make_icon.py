"""Draws the app icon: a Lorenz butterfly in pale ink on the dark rounded square of the interface.

    python tools/make_icon.py      writes assets/icon.png (1024 px), assets/icon.ico (Windows), assets/icon.icns (macOS)

Standard library only. Each size is drawn on its own, with the line thicker at small sizes so it stays visible.
"""
import math
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from plotter.thumbnail import _png  # noqa: E402

BG, BORDER, INK = (14, 17, 20), (39, 52, 62), (168, 220, 255)
OUT = Path(__file__).resolve().parent.parent / "assets"


def lorenz(n=2600, dt=0.006):
    x, y, z, pts = 0.1, 0.0, 0.0, []
    for i in range(n + 600):
        dx, dy, dz = 10 * (y - x), x * (28 - z) - y, x * y - 8 / 3 * z
        x, y, z = x + dx * dt, y + dy * dt, z + dz * dt
        if i >= 600:  # skip the approach to the attractor
            pts.append((x, z))
    return pts


def draw(size, margin):
    """RGBA rows of the icon at size x size. margin: empty space around the square, as a fraction of size."""
    lo, hi = size * margin, size * (1 - margin)
    side = hi - lo
    radius = side * 0.22
    a = [0.0] * (size * size)   # square coverage
    b = [0.0] * (size * size)   # border coverage
    edge = max(1.0, size / 256)
    for py in range(size):
        for px in range(size):
            cx, cy = px + 0.5, py + 0.5
            # signed distance to the rounded square
            qx = abs(cx - size / 2) - (side / 2 - radius)
            qy = abs(cy - size / 2) - (side / 2 - radius)
            d = math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - radius
            a[py * size + px] = min(1.0, max(0.0, 0.5 - d))
            b[py * size + px] = min(1.0, max(0.0, 0.5 - abs(d + edge / 2) + edge / 2))

    pts = lorenz()
    xs, zs = [p[0] for p in pts], [p[1] for p in pts]
    w, h = max(xs) - min(xs), max(zs) - min(zs)
    k = side * 0.68 / max(w, h)
    ox = size / 2 - (min(xs) + w / 2) * k
    oy = size / 2 + (min(zs) + h / 2) * k
    line = [0.0] * (size * size)
    r = max(0.6, size * 0.0042) if size >= 64 else 0.45 + size / 80  # half width in px
    proj = [(ox + x * k, oy - z * k) for x, z in pts]
    step = max(1, int(len(proj) / (size * 6)))  # fewer, longer segments at small sizes
    proj = proj[::step]
    for (x0, y0), (x1, y1) in zip(proj, proj[1:]):
        ux, uy = x1 - x0, y1 - y0
        ll = ux * ux + uy * uy or 1e-9
        for py in range(int(min(y0, y1) - r - 1), int(max(y0, y1) + r + 2)):
            if not 0 <= py < size:
                continue
            for px in range(int(min(x0, x1) - r - 1), int(max(x0, x1) + r + 2)):
                if not 0 <= px < size:
                    continue
                cx, cy = px + 0.5, py + 0.5
                t = max(0.0, min(1.0, ((cx - x0) * ux + (cy - y0) * uy) / ll))
                dd = math.hypot(cx - x0 - t * ux, cy - y0 - t * uy)
                c = min(1.0, max(0.0, r + 0.5 - dd))
                i = py * size + px
                if c > line[i]:
                    line[i] = c

    rows = []
    for py in range(size):
        row = bytearray(size * 4)
        for px in range(size):
            i = py * size + px
            cov = a[i]
            if cov <= 0:
                continue
            col = [BG[j] + (BORDER[j] - BG[j]) * b[i] for j in range(3)]
            l = line[i] * 0.92
            col = [col[j] + (INK[j] - col[j]) * l for j in range(3)]
            row[px * 4:px * 4 + 4] = bytes((*(int(round(v)) for v in col), int(round(255 * cov))))
        rows.append(row)
    return rows


def png(size, margin):
    return _png(size, size, draw(size, margin))


def ico(images):
    """A Windows .ico holding PNG images: [(size, png bytes)]."""
    head = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries, data = b"", b""
    for size, img in images:
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(img), offset + len(data))
        data += img
    return head + entries + data


def icns(images):
    """A macOS .icns holding PNG images: [(type code, png bytes)]."""
    body = b"".join(code + struct.pack(">I", len(img) + 8) + img for code, img in images)
    return b"icns" + struct.pack(">I", len(body) + 8) + body


def main():
    OUT.mkdir(exist_ok=True)
    big = png(1024, 0.04)
    (OUT / "icon.png").write_bytes(big)
    (OUT / "icon.ico").write_bytes(ico([(s, png(s, 0.04)) for s in (16, 24, 32, 48, 64, 128, 256)]))
    mac = {s: png(s, 0.1) for s in (32, 64, 128, 256, 512, 1024)}  # macOS icons keep a margin round the square
    (OUT / "icon.icns").write_bytes(icns([(b"ic11", mac[32]), (b"ic12", mac[64]), (b"ic07", mac[128]),
                                          (b"ic08", mac[256]), (b"ic13", mac[256]), (b"ic09", mac[512]),
                                          (b"ic14", mac[512]), (b"ic10", mac[1024])]))
    print("wrote", ", ".join(p.name for p in sorted(OUT.iterdir())))


if __name__ == "__main__":
    main()
