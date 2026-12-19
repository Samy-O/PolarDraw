"""PolarDraw: plot SVGs on a Makelangelo polargraph (Huge or 5), streamed over USB serial.

    python app.py            desktop window (pywebview, Edge WebView2 on Windows)
    python app.py --browser  same app in your browser, served on all interfaces (fallback, and for tests)
"""
import importlib.util
import json
import os
import sys
import threading
from pathlib import Path

from plotter import __version__
from plotter.session import Session

APP = "PolarDraw"
# Bundled files: next to this script, or in PyInstaller's unpacked folder when frozen.
HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
UI = HERE / "ui"
ICON = HERE / "assets" / "icon.png"


def say(msg):
    if sys.stdout:  # a frozen windowed app, or pythonw, has no console to print to
        print(msg, flush=True)
METHODS = ["init", "ports", "set_conn", "set_ui", "load_text", "select", "remove", "duplicate", "save_gcode", "gcode_text", "update", "fit", "connect",
           "disconnect", "gcode_line", "jog", "shadow", "job", "answer_prompt", "check_send", "send"]


class Api:
    """What the page can call: window.pywebview.api.<name>(...). Only methods, so pywebview has nothing else to walk."""

    # pywebview builds its JS stubs from these signatures: keep the parameters named.
    def __init__(self, session, open_path=None):
        self._s = session
        self._open = open_path

    def init(self):
        path, self._open = self._open, None  # only on the first load of the page
        return self._s.init(path)
    def ports(self): return self._s.ports()
    def set_conn(self, conn): return self._s.set_conn(conn)
    def set_ui(self, ui): return self._s.set_ui(ui)
    def load_text(self, name, text): return self._s.load_text(name, text)
    def select(self, item_id): return self._s.select(item_id)
    def remove(self, item_id): return self._s.remove(item_id)
    def duplicate(self, item_id): return self._s.duplicate(item_id)
    def save_gcode(self): return self._s.save_gcode()
    def gcode_text(self): return self._s.current_gcode()
    def update(self, settings, layers_on=None, include_fill=None): return self._s.update(settings, layers_on, include_fill)
    def fit(self, settings): return self._s.fit(settings)
    def connect(self, conn=None): return self._s.connect(conn)
    def disconnect(self): return self._s.disconnect()
    def gcode_line(self, line): return self._s.gcode_line(line)
    def jog(self, what, step=None): return self._s.jog(what, step)
    def shadow(self): return self._s.shadow()
    def job(self, cmd): return self._s.job(cmd)
    def answer_prompt(self, choice): return self._s.answer_prompt(choice)
    def check_send(self): return self._s.check_send()
    def send(self): return self._s.send()


def file_arg():
    return next((a for a in sys.argv[1:] if not a.startswith("--")), None)


def software_rendering():
    """Draw in software on Linux. Qt's web engine aborts at start when GPU setup fails, which it does with no GPU
    (WSL, a VM) and on PCs whose graphics libraries differ from those the app bundles. A 2D page needs no GPU.
    Values already in the environment win; POLARDRAW_GPU=1 keeps the GPU."""
    if os.environ.get("POLARDRAW_GPU") == "1":
        return
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu")
    os.environ.setdefault("QT_QUICK_BACKEND", "software")
    os.environ.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")


def run_window():
    if sys.platform.startswith("linux"):
        software_rendering()  # before Qt is imported: it reads these once
    import webview

    holder = {}

    def emit(event):
        w = holder.get("w")
        if w:
            try:
                w.evaluate_js(f"window.onPy({json.dumps(event)})")
            except Exception:
                pass  # the window is closing

    class Dialogs:
        @staticmethod
        def save_file(name):
            kind = getattr(getattr(webview, "FileDialog", None), "SAVE", None) or webview.SAVE_DIALOG
            r = holder["w"].create_file_dialog(kind, save_filename=name, file_types=("G-code (*.gcode)",))
            return (r[0] if isinstance(r, (list, tuple)) else r) or None

    session = Session(emit, Dialogs())
    # #desktop tells the page to use pywebview's bridge rather than HTTP
    w = webview.create_window(APP, str(UI / "index.html") + "#desktop", js_api=Api(session, file_arg()),
                              width=1280, height=820, min_size=(1080, 600), background_color="#0e1114",
                              text_select=False)
    holder["w"] = w
    w.events.closing += lambda: session.close()
    # Private mode: a fresh browser profile and a free port on each start. Without it pywebview keeps a cache on a
    # fixed port, and after an update the window showed the previous version's page. Settings are not kept there.
    options = {"private_mode": True}
    if sys.platform.startswith("linux"):
        # Qt WebEngine can be bundled in the frozen app; GTK's WebKit cannot, so prefer Qt when it is there.
        if importlib.util.find_spec("qtpy"):
            options["gui"] = "qt"
        if ICON.exists():
            options["icon"] = str(ICON)
    webview.start(**options)


def run_browser(port=8765, open_browser=True):
    """The same page in a normal browser: calls go over HTTP, events are polled."""
    import queue
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    events = queue.Queue()
    session = Session(events.put)
    api = Api(session, file_arg())

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(UI), **k)

        def log_message(self, *a):
            pass

        def _json(self, obj):
            body = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/events":
                out = []
                try:
                    while True:
                        out.append(events.get_nowait())
                except queue.Empty:
                    pass
                return self._json(out)
            return super().do_GET()

        def do_POST(self):
            name = self.path.removeprefix("/api/")
            if name not in METHODS:
                self.send_error(404)
                return
            args = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"[]")
            try:
                result = getattr(api, name)(*args)
            except Exception as e:
                result = {"error": str(e)}
            self._json(result)

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    say(f"{APP} {__version__} running at {url}  (Ctrl+C to quit)")
    if open_browser:
        import webbrowser
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        session.close()


def check_gui():
    """For the release workflow: load what the window needs without opening it. Exit code 0 if it loads."""
    try:
        if sys.platform == "win32":
            import clr  # noqa: F401  .NET and Python.Runtime.dll, which a downloaded zip can block
            import webview.platforms.winforms  # noqa: F401
        say("gui ok")
        return 0
    except Exception as e:
        say(f"gui failed: {e}")
        return 1


def main():
    if "--version" in sys.argv:
        say(__version__)
        return
    if "--check-gui" in sys.argv:
        sys.exit(check_gui())
    if "--browser" in sys.argv:
        port = next((int(a.split("=", 1)[1]) for a in sys.argv if a.startswith("--port=")), 8765)
        run_browser(port, open_browser="--no-open" not in sys.argv)
    else:
        run_window()


if __name__ == "__main__":
    main()
