import json
import sys
import threading
import urllib.error
import urllib.request

import pytest

import config
import desktop_app
import shop_status


@pytest.fixture
def panel(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SHOP_STATUS_FILE", str(tmp_path / "shop_status.json"))
    stand_in = tmp_path / "standin.py"
    stand_in.write_text("import time\nprint('Bot starting', flush=True)\nwhile True:\n    time.sleep(0.2)\n")
    controller = desktop_app.Controller(command=[sys.executable, "-u", str(stand_in)], cwd=str(tmp_path))
    server, token = desktop_app.serve(controller, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield controller, f"http://127.0.0.1:{server.server_address[1]}", token
    if controller.running():
        controller.stop()
    server.shutdown()
    server.server_close()


def call(base, path, token=None, host=None, body=None):
    request = urllib.request.Request(base + path, method="POST" if token is not None else "GET")
    if token is not None:
        request.add_header("X-Panel-Token", token)
        request.data = json.dumps(body or {}).encode()
    if host:
        request.add_header("Host", host)
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return reply.status, json.loads(reply.read() or b"{}") if "json" in reply.headers["Content-Type"] else {}
    except urllib.error.HTTPError as exc:
        return exc.code, {}


def test_start_and_stop_really_start_and_stop_the_process(panel):
    controller, base, token = panel
    assert call(base, "/state")[1]["running"] is False
    assert call(base, "/do/start", token)[1]["state"]["running"] is True
    pid = controller.process.pid
    assert call(base, "/do/start", token)[1]["message"] == "The bot is already running."
    assert controller.process.pid == pid                      # never two copies
    assert call(base, "/do/stop", token)[1]["state"]["running"] is False
    assert controller.process.poll() is not None


def test_pause_and_resume_write_the_switch_the_bot_reads(panel):
    _, base, token = panel
    state = call(base, "/do/pause", token, body={"note": "Back on Monday."})[1]["state"]
    assert state["open"] is False and not shop_status.is_open()
    assert "Back on Monday." in shop_status.closed_text()
    assert call(base, "/do/resume", token)[1]["state"]["open"] is True and shop_status.is_open()


def test_only_this_computer_with_the_page_token_can_press_buttons(panel):
    controller, base, token = panel
    assert call(base, "/do/start", "")[0] == 403                   # no token
    assert call(base, "/do/start", "guess")[0] == 403              # wrong token
    assert call(base, "/do/start", token, host="evil.example")[0] == 403
    assert call(base, "/state", host="evil.example")[0] == 403
    assert call(base, "/do/format-disk", token)[0] == 404
    assert not controller.running()
