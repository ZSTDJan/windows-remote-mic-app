"""One isolated CPU rewrite per recording. Never open an external connection."""
from __future__ import annotations

import http.client
import json
import os
import secrets
import socket
import subprocess
import threading
import time

from . import polish_assets
from .child_job import ChildJob


def _launch(base, alias, token, port):
    runtime = base / polish_assets.RUNTIME
    threads = str(min(6, os.cpu_count() or 1))
    # Do not inherit llama overrides, proxy settings, unrelated DLL directories or API keys.
    env = {k: v for k, v in os.environ.items()
           if k.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "SYSTEMDRIVE"}}
    env["LLAMA_API_KEY"] = token
    args = [
        str(runtime / "llama-server.exe"), "-m", str(base / polish_assets.MODEL.name),
        "--host", "127.0.0.1", "--port", str(port), "-a", alias,
        "-t", threads, "-tb", threads, "-ngl", "0", "-c", "4096", "-np", "1",
        "--offline", "--no-webui", "--load-mode", "none", "--no-cache-prompt",
        "--log-disable", "--reasoning", "off", "--cache-ram", "0",
    ]
    return subprocess.Popen(args, cwd=runtime, env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=subprocess.CREATE_NO_WINDOW)


def _generate(proc, port, alias, token, messages, cancel, deadline):
    # Authenticate the freshly launched server by its independent random model
    # name before transmitting text. Reuse that exact connection, never a proxy.
    auth = {"Authorization": "Bearer " + token}
    while not cancel.is_set() and time.monotonic() < deadline and proc.poll() is None:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            try:
                conn.request("GET", "/v1/models", headers=auth)
                response = conn.getresponse()
            except (ConnectionRefusedError, TimeoutError):
                cancel.wait(.05)
                continue
            data = response.read(65536)
            if response.status == 503:
                cancel.wait(.05)
                continue
            if (response.status != 200 or conn.sock is None
                    or [m["id"] for m in json.loads(data)["data"]] != [alias]):
                raise ValueError("unexpected polish server")
            remaining = deadline - time.monotonic()
            if remaining <= 0 or cancel.is_set() or proc.poll() is not None:
                break
            conn.auto_open = False
            conn.sock.settimeout(remaining)
            payload = dict(model=alias, messages=messages, stream=False, temperature=0,
                           seed=42, max_tokens=1536, cache_prompt=False,
                           chat_template_kwargs={"enable_thinking": False})
            conn.request("POST", "/v1/chat/completions", json.dumps(payload).encode(),
                         {**auth, "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("polish failed")
            body = json.loads(response.read(1024 * 1024))
            choice = body["choices"][0]
            if (choice["finish_reason"] != "stop" or body.get("truncated")
                    or choice["message"].get("reasoning_content")):
                raise ValueError("incomplete polish")
            return choice["message"]["content"]
        finally:
            conn.close()
    raise TimeoutError("local polish stopped")


def rewrite(root, messages, cancel, seconds):
    deadline = time.monotonic() + seconds
    if cancel.is_set():
        raise TimeoutError
    base = polish_assets.verify(root)
    if cancel.is_set() or time.monotonic() >= deadline:
        raise TimeoutError
    alias, token = secrets.token_hex(16), secrets.token_hex(32)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    job = ChildJob()
    proc = watcher = None
    done = threading.Event()

    def stop_if_cancelled():
        while not done.wait(.05):
            if cancel.is_set() or time.monotonic() >= deadline:
                proc.kill()
                break

    try:
        proc = _launch(base, alias, token, port)
        job.assign(proc)
        watcher = threading.Thread(target=stop_if_cancelled, name="PolishCancel", daemon=True)
        watcher.start()
        output = _generate(proc, port, alias, token, messages, cancel, deadline)
        if cancel.is_set() or time.monotonic() >= deadline:
            raise TimeoutError
        return output
    finally:
        done.set()
        try:
            if watcher is not None and watcher.ident is not None:
                watcher.join()
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=3)
        finally:
            job.close()
