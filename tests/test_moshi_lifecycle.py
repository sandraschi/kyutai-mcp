"""Moshi must not outlive its use. A small HTTP server stands in for the real one."""

from __future__ import annotations

import importlib.util
import socket
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from kyutai_mcp import moshi_lifecycle

REPO = Path(__file__).resolve().parents[1]
FAKE_MOSHI = "import http.server,sys; http.server.HTTPServer(('127.0.0.1',int(sys.argv[1])),http.server.BaseHTTPRequestHandler).serve_forever()"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait(condition, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return False


def _accepts(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture
def fake_moshi():
    port = _free_port()
    proc = subprocess.Popen([sys.executable, "-c", FAKE_MOSHI, str(port)], text=True)
    assert _wait(lambda: _accepts(port), 30)
    yield proc, port
    if proc.poll() is None:
        proc.kill()


def test_stops_when_idle(fake_moshi, monkeypatch):
    proc, port = fake_moshi
    monkeypatch.setenv("KYUTAI_MOSHI_IDLE_MINUTES", "0.02")
    moshi_lifecycle.supervise(proc, f"http://127.0.0.1:{port}", check_seconds=0.2)
    assert _wait(lambda: proc.poll() is not None, 20)
    assert _wait(lambda: not _accepts(port), 10)


def test_stays_up_while_a_client_is_connected(fake_moshi, monkeypatch):
    proc, port = fake_moshi
    monkeypatch.setenv("KYUTAI_MOSHI_IDLE_MINUTES", "0.02")
    client = subprocess.Popen(
        [
            sys.executable,
            "-c",
            f"import socket,time; s=socket.create_connection(('127.0.0.1',{port})); print('up',flush=True); time.sleep(60)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert client.stdout is not None
        assert client.stdout.readline().strip() == "up"
        moshi_lifecycle.supervise(proc, f"http://127.0.0.1:{port}", check_seconds=0.2)
        time.sleep(4)
        assert proc.poll() is None
    finally:
        client.kill()
    assert _wait(lambda: proc.poll() is not None, 20)


def test_own_health_probe_does_not_count_as_use(fake_moshi):
    _, port = fake_moshi
    with socket.create_connection(("127.0.0.1", port)):
        assert not moshi_lifecycle.has_client(port)


def test_zero_disables_the_idle_limit(monkeypatch):
    monkeypatch.setenv("KYUTAI_MOSHI_IDLE_MINUTES", "0")
    assert moshi_lifecycle.idle_minutes() == 0
    monkeypatch.setenv("KYUTAI_MOSHI_IDLE_MINUTES", "soon")
    assert moshi_lifecycle.idle_minutes() == moshi_lifecycle.DEFAULT_IDLE_MINUTES


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows only")
def test_ends_when_its_starter_is_killed():
    port = _free_port()
    starter = (
        "import subprocess,sys,time\n"
        "from kyutai_mcp.moshi_lifecycle import supervise\n"
        f"p=subprocess.Popen([sys.executable,'-c',{FAKE_MOSHI!r},'{port}'],text=True)\n"
        f"supervise(p,'http://127.0.0.1:{port}')\n"
        "print(p.pid,flush=True)\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", starter], stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None
    moshi_pid = int(proc.stdout.readline())
    assert _wait(lambda: _accepts(port), 30)
    # Kill the real interpreter too: a venv python.exe is only a launcher.
    for p in psutil.Process(proc.pid).children(recursive=False):
        if p.pid != moshi_pid:
            p.kill()
    proc.kill()
    assert _wait(lambda: not psutil.pid_exists(moshi_pid) and not _accepts(port), 15)


def test_backend_does_not_start_moshi_unless_asked(monkeypatch):
    spec = importlib.util.spec_from_file_location("kyutai_web_app", REPO / "webapp" / "backend" / "app.py")
    assert spec is not None and spec.loader is not None
    app = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "kyutai_web_app", app)
    spec.loader.exec_module(app)
    started: list[bool] = []
    monkeypatch.setattr(app, "_apply_moshi_discovery", lambda: {"validation": {"ready_to_start": True}})
    monkeypatch.setattr(app, "_moshi_service_start_sync", lambda **_: started.append(True))

    monkeypatch.delenv("KYUTAI_AUTO_START_MOSHI", raising=False)
    app._schedule_moshi_autostart()
    time.sleep(0.5)
    assert started == []

    monkeypatch.setenv("KYUTAI_AUTO_START_MOSHI", "1")
    app._schedule_moshi_autostart()
    assert _wait(lambda: started == [True], 5)
