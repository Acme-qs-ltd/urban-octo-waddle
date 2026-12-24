"""
Desktop control panel for the shop bot.

    python desktop_app.py

Opens a small window in your browser with Start, Stop, Pause and Resume
buttons, the go-live check and the bot's recent log. It runs on the computer
the bot runs on, listens on this computer only (127.0.0.1), and needs nothing
beyond what the bot already needs.

Start / Stop turn the bot program itself on and off on this computer.
Pause / Resume keep the bot running but stop it taking new orders; the same
switch as /pause and /resume in Telegram.
"""

import collections
import html
import json
import os
import secrets
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import shop_status

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.getenv("SHOP_PANEL_PORT", "8765"))


class Controller:
    """Owns the bot process. No window code in here, so it can be tested on its own."""

    def __init__(self, command=None, cwd=HERE):
        self.command = command or [sys.executable, "-u", os.path.join(HERE, "bot.py")]
        self.cwd = cwd
        self.process = None
        self.log = collections.deque(maxlen=400)
        self._lock = threading.Lock()

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def _pump(self, stream):
        for line in stream:
            self.log.append(line.rstrip())
        code = self.process.wait() if self.process else None
        self.log.append(f"[panel] bot stopped (exit code {code})")

    def start(self) -> str:
        with self._lock:
            if self.running():
                return "The bot is already running."
            self.process = subprocess.Popen(
                self.command, cwd=self.cwd, text=True, errors="replace",
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
            self.log.append("[panel] bot started")
            threading.Thread(target=self._pump, args=(self.process.stdout,), daemon=True).start()
            return "Bot started."

    def stop(self) -> str:
        with self._lock:
            if not self.running():
                return "The bot is not running."
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
            return "Bot stopped."

    def preflight(self) -> str:
        result = subprocess.run(
            [sys.executable, os.path.join(HERE, "preflight.py")],
            cwd=self.cwd, capture_output=True, text=True, errors="replace", timeout=120,
        )
        for line in (result.stdout + result.stderr).splitlines():
            self.log.append("[check] " + line)
        return "Go-live check passed." if result.returncode == 0 else "Go-live check found things to fix (see the log)."

    def pause(self, note: str = "") -> str:
        shop_status.set_open(False, note)
        return "Shop paused: no new orders."

    def resume(self) -> str:
        shop_status.set_open(True)
        return "Shop resumed: taking orders."

    def snapshot(self) -> dict:
        status = shop_status.read()
        return {
            "running": self.running(),
            "open": status["open"],
            "note": status["note"],
            "log": list(self.log)[-200:],
        }


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Shop control</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  body { font: 16px/1.5 system-ui, sans-serif; margin: 0; background: #f4f4f2; color: #1c1c1a; }
  main { max-width: 720px; margin: 0 auto; padding: 24px 20px 40px; }
  h1 { font-size: 22px; margin: 0 0 20px; }
  section { background: #fff; border: 1px solid #deded8; border-radius: 10px; padding: 18px 20px; margin-bottom: 16px; }
  h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .06em; color: #6b6b63; margin: 0 0 6px; }
  .state { font-size: 20px; font-weight: 600; margin: 0 0 4px; }
  .on { color: #1d6b3a; } .off { color: #9a2b1f; } .paused { color: #8a5a00; }
  p.hint { margin: 0 0 14px; color: #55554e; font-size: 14px; }
  button { font: inherit; font-weight: 600; padding: 10px 18px; border-radius: 8px; border: 1px solid #1c1c1a;
           background: #1c1c1a; color: #fff; cursor: pointer; margin-right: 8px; }
  button.secondary { background: #fff; color: #1c1c1a; }
  button:disabled { opacity: .35; cursor: default; }
  button:focus-visible, input:focus-visible { outline: 3px solid #2f6fed; outline-offset: 2px; }
  input { font: inherit; padding: 9px 10px; border: 1px solid #b9b9b0; border-radius: 8px; width: 100%;
          box-sizing: border-box; margin-bottom: 12px; }
  label { display: block; font-size: 14px; margin-bottom: 4px; }
  pre { background: #1c1c1a; color: #e8e8e2; padding: 12px; border-radius: 8px; height: 260px; overflow: auto;
        font-size: 12.5px; margin: 10px 0 0; white-space: pre-wrap; word-break: break-word; }
  #message { min-height: 24px; font-weight: 600; margin: 0 0 12px; }
</style></head><body><main>
<h1>Shop control</h1>
<p id="message" role="status" aria-live="polite"></p>

<section>
  <h2>Bot program on this computer</h2>
  <p class="state" id="runState">Checking</p>
  <p class="hint">Stopped means the bot answers nobody and no payments are detected.</p>
  <button id="start">Start bot</button>
  <button id="stop" class="secondary">Stop bot</button>
</section>

<section>
  <h2>Taking orders</h2>
  <p class="state" id="openState">Checking</p>
  <p class="hint">Paused: buyers can't order, but payments for orders already placed are still detected.
     Same switch as /pause and /resume in Telegram.</p>
  <label for="note">Message buyers see while paused (optional)</label>
  <input id="note" maxlength="300" placeholder="Back on Monday.">
  <button id="pause">Pause shop</button>
  <button id="resume" class="secondary">Resume shop</button>
</section>

<section>
  <h2>Checks and log</h2>
  <button id="preflight" class="secondary">Run go-live check</button>
  <pre id="log" tabindex="0" aria-label="Bot log"></pre>
</section>
</main>
<script>
const token = "__TOKEN__";
const $ = id => document.getElementById(id);
function show(s) {
  $("runState").textContent = s.running ? "Running" : "Stopped";
  $("runState").className = "state " + (s.running ? "on" : "off");
  $("openState").textContent = s.open ? "Open" : "Paused" + (s.note ? ": " + s.note : "");
  $("openState").className = "state " + (s.open ? "on" : "paused");
  $("start").disabled = s.running; $("stop").disabled = !s.running;
  $("pause").disabled = !s.open; $("resume").disabled = s.open;
  const log = $("log"), atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
  log.textContent = s.log.join("\\n") || "Nothing logged yet.";
  if (atEnd) log.scrollTop = log.scrollHeight;
}
async function refresh() {
  try { show(await (await fetch("/state")).json()); }
  catch (e) { $("message").textContent = "The control panel has been closed. Run desktop_app.py again."; }
}
async function act(action) {
  $("message").textContent = "Working";
  const r = await fetch("/do/" + action, {method: "POST", headers: {"X-Panel-Token": token,
    "Content-Type": "application/json"}, body: JSON.stringify({note: $("note").value})});
  const data = await r.json();
  $("message").textContent = data.message; show(data.state);
}
for (const id of ["start", "stop", "pause", "resume", "preflight"]) $(id).onclick = () => act(id);
refresh(); setInterval(refresh, 2000);
</script></body></html>
"""


def make_handler(controller: Controller, token: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the terminal quiet
            pass

        def _send(self, code, body, kind="application/json"):
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _local(self) -> bool:
            # Only this computer, addressed as itself: stops another website
            # from driving the panel through the browser.
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")

        def do_GET(self):
            if not self._local():
                self._send(403, "{}")
            elif self.path == "/":
                self._send(200, PAGE.replace("__TOKEN__", html.escape(token)), "text/html")
            elif self.path == "/state":
                self._send(200, json.dumps(controller.snapshot()))
            else:
                self._send(404, "{}")

        def do_POST(self):
            if not self._local() or not secrets.compare_digest(self.headers.get("X-Panel-Token") or "", token):
                self._send(403, "{}")
                return
            action = self.path.removeprefix("/do/")
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 4096)
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                body = {}
            actions = {
                "start": controller.start,
                "stop": controller.stop,
                "resume": controller.resume,
                "preflight": controller.preflight,
                "pause": lambda: controller.pause(str(body.get("note") or "")),
            }
            if action not in actions:
                self._send(404, "{}")
                return
            try:
                message = actions[action]()
            except Exception as exc:  # noqa: BLE001
                message = f"That didn't work: {exc}"
            self._send(200, json.dumps({"message": message, "state": controller.snapshot()}))

    return Handler


def serve(controller: Controller, port: int = PORT):
    token = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(controller, token))
    return server, token


def main():
    controller = Controller()
    try:
        server, _ = serve(controller)
    except OSError:
        print(f"The control panel is already open at http://127.0.0.1:{PORT}")
        webbrowser.open(f"http://127.0.0.1:{PORT}")
        return
    url = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"Shop control panel: {url}\nClose this window (or press Ctrl+C) to stop the panel and the bot.")
    threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Closing the control panel.")  # Ctrl+C is the normal way out; cleanup is below
    finally:
        if controller.running():
            controller.stop()
        server.server_close()


if __name__ == "__main__":
    main()
