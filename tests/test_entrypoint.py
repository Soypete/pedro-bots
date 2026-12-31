import os
from pathlib import Path
import subprocess
import sys

import pytest

FAKE = """#!/usr/bin/env python3
import os, signal, socket, sys, time
from pathlib import Path
assert sys.argv[1:] == ["serve"]
mode = os.environ["KEI_RUNTIME_STATE_DIR"]
if mode == "exit":
    sys.exit(0)
def drain(*args):
    time.sleep(.1)
    Path("flushed").touch()
    sys.exit(0)
signal.signal(signal.SIGTERM, drain)
s = socket.socket(socket.AF_UNIX)
s.bind(os.environ["KEI_RUNTIME_SOCKET_PATH"])
s.listen()
conn, _ = s.accept()
assert conn.recv(4096).startswith(b"GET /readyz ")
status = b"503" if mode == "unready" else b"200"
conn.sendall(b"HTTP/1.0 " + status + b" OK\\r\\n\\r\\n")
conn.close()
while mode != "die" or not Path("started").exists():
    time.sleep(.01)
"""


@pytest.mark.parametrize("mode", ["ready", "exit", "unready", "missing", "die"])
def test_supervision(tmp_path, mode):
    proxy = tmp_path / "kei-proxy"
    if mode != "missing":
        proxy.write_text(FAKE)
        proxy.chmod(0o755)
    env = dict(PATH=os.pathsep.join([str(tmp_path), str(Path(sys.executable).parent)]),
               KEI_PROXY_SERVE="true", KEI_RUNTIME_SOCKET_PATH="runtime.sock",
               KEI_RUNTIME_TOKEN="fixture", KEI_RUNTIME_STATE_DIR=mode,
               KEI_RUNTIME_CONTROL_PLANE_URL="https://example.org",
               PEDRO_BOTS_KEI_SERVICE_PRINCIPAL="pedro-bots-cfp",
               KEI_PROXY_READY_TIMEOUT="2")
    job = """import pathlib, sys, time
pathlib.Path("started").touch()
if sys.argv[1] == "die":
    time.sleep(2)
    pathlib.Path("escaped").touch()
sys.exit(37)
"""
    script = Path(__file__).parents[1] / "deploy/entrypoint.py"
    result = subprocess.run([sys.executable, script, sys.executable, "-c", job, mode],
                            env=env, cwd=tmp_path, timeout=8)
    assert (tmp_path / "started").exists() == (mode in ("ready", "die"))
    assert not (tmp_path / "escaped").exists()
    if mode == "ready":
        assert result.returncode == 37
        assert (tmp_path / "flushed").exists()
    else:
        assert result.returncode not in (0, 37)
