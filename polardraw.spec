# PyInstaller build of PolarDraw, for Windows, macOS and Linux:
#     pyinstaller polardraw.spec
# Output in dist/: "PolarDraw/" (a folder with the program), and on macOS "PolarDraw.app".
# A folder, not a single file: it starts faster and antivirus programs flag it less often.
import re
import sys
from pathlib import Path

ROOT = Path(SPECPATH)
VERSION = re.search(r'__version__ = "([^"]+)"', (ROOT / "plotter" / "__init__.py").read_text()).group(1)
NAME = "PolarDraw"
MAC = sys.platform == "darwin"
WINDOWS = sys.platform == "win32"
LINUX = sys.platform.startswith("linux")

# Libraries Qt's window and web engine load on Linux that a desktop may not have: without them the app exits before
# its window opens. Bundled, so it starts without installing anything. Install them on the build machine first
# (see .github/workflows/build.yml); the build stops if one is missing.
LINUX_LIBS = ["libwayland-server.so.0", "libxkbcommon-x11.so.0", "libxcb-cursor.so.0", "libxcb-icccm.so.4",
              "libxcb-image.so.0", "libxcb-keysyms.so.1", "libxcb-render-util.so.0", "libxcb-shape.so.0",
              "libxcb-util.so.1", "libxcb-xkb.so.1"]


def system_libs(names):
    import subprocess
    found = {}
    for line in subprocess.run(["ldconfig", "-p"], capture_output=True, text=True).stdout.splitlines():
        name, _, path = line.strip().partition(" => ")
        name = name.split(" ")[0]
        if name in names and "x86-64" in line and name not in found:
            found[name] = path
    missing = [n for n in names if n not in found]
    if missing:
        raise SystemExit(f"Install these libraries before building: {', '.join(missing)}")
    return [(path, ".") for path in found.values()]


a = Analysis(
    [str(ROOT / "app.py")],
    pathex=[str(ROOT)],
    binaries=system_libs(LINUX_LIBS) if LINUX else [],
    datas=[(str(ROOT / "ui"), "ui"), (str(ROOT / "assets" / "icon.png"), "assets")],
    excludes=["tkinter", "unittest", "pydoc", "test"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=NAME,
    console=False,                      # a window app: no terminal next to it
    icon=str(ROOT / "assets" / ("icon.ico" if WINDOWS else "icon.icns")),
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name=NAME, upx=False)

if WINDOWS:
    # .NET reads <exe>.config from next to the program: see the comment in the file
    import shutil
    shutil.copy(ROOT / "assets" / f"{NAME}.exe.config", Path(DISTPATH) / NAME / f"{NAME}.exe.config")

if MAC:
    app = BUNDLE(
        coll,
        name=f"{NAME}.app",
        icon=str(ROOT / "assets" / "icon.icns"),
        bundle_identifier="io.github.samy-o.polardraw",
        version=VERSION,
        info_plist={
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "NSHighResolutionCapable": True,
            # the window loads the interface from a small server on 127.0.0.1
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
            "LSMinimumSystemVersion": "11.0",
        },
    )
