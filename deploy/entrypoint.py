"""Supervise one CronJob and its private Kei daemon."""
import http.client
import os
import signal
import socket
import subprocess
import sys
import time


def ready(path):
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(1)
            sock.connect(path)
            sock.sendall(b"GET /readyz HTTP/1.0\r\nHost: kei-proxy\r\n\r\n")
            with http.client.HTTPResponse(sock) as response:
                response.begin()
                return response.status == 200
    except (OSError, http.client.HTTPException):
        return False


def stop(process, timeout):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def main(command):
    if os.getenv("KEI_PROXY_SERVE") != "true":
        os.execvp(command[0], command)

    for key in ("KEI_RUNTIME_TOKEN", "KEI_RUNTIME_SOCKET_PATH", "KEI_RUNTIME_STATE_DIR",
                "KEI_RUNTIME_CONTROL_PLANE_URL", "PEDRO_BOTS_KEI_SERVICE_PRINCIPAL"):
        if not os.getenv(key, "").strip():
            sys.exit(f"Missing {key}")
    os.environ["PEDRO_BOTS_POLICY"] = "kei"
    interrupted = 0

    def interrupt(signum, frame):
        nonlocal interrupted
        interrupted = signum

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGINT, interrupt)
    env = {k: v for k, v in os.environ.items() if k.startswith("KEI_RUNTIME_") or k == "PATH"}
    proxy = subprocess.Popen(["kei-proxy", "serve"], env=env)
    try:
        deadline = time.monotonic() + float(os.getenv("KEI_PROXY_READY_TIMEOUT", "60"))
        while not interrupted and proxy.poll() is None and time.monotonic() < deadline:
            if ready(env["KEI_RUNTIME_SOCKET_PATH"]):
                break
            time.sleep(0.2)
        else:
            sys.exit("kei-proxy failed readiness")

        if interrupted or proxy.poll() is not None:
            return 1
        job = subprocess.Popen(command)
        try:
            while not interrupted:
                try:
                    code = job.wait(timeout=0.1)
                    return code if code >= 0 else 128 - code
                except subprocess.TimeoutExpired:
                    if proxy.poll() is not None:
                        sys.exit("kei-proxy exited during job")
            return 128 + interrupted
        finally:
            stop(job, 5)
    finally:
        stop(proxy, 20)  # allow SIGTERM audit drain within the pod grace period


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
