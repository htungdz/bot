"""main.py — Chạy song song 2 bot Telegram độc lập (LC79 + BETVIP) trong 1 service.

Mỗi bot chạy trong 1 tiến trình riêng với:
- TOKEN riêng: LC79_TOKEN (hoặc TOKEN) cho LC79, BETVIP_TOKEN cho BETVIP.
- GAME_KIND riêng: lc79 / betvip -> domain, Origin/Referer, Socket.IO namespace riêng.
- SQLite DB riêng: lc79_bot.sqlite3 / betvip_bot.sqlite3.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

procs: dict[str, subprocess.Popen] = {}
stop_event = threading.Event()


def _start_health_server() -> None:
    port = int(os.environ.get("PORT") or "10000")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            alive = {k: (p.poll() is None) for k, p in procs.items()}
            body = f"OK {alive}".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:
            return

    srv = HTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"[main] Health server listening on :{port}", flush=True)


def _spawn(name: str, extra_env: dict[str, str]) -> subprocess.Popen:
    env = os.environ.copy()
    env.update(extra_env)
    print(f"[main] Starting {name} bot...", flush=True)
    return subprocess.Popen([sys.executable, "bot.py"], env=env)


def _configured_bots() -> list[tuple[str, dict[str, str]]]:
    bots: list[tuple[str, dict[str, str]]] = []
    lc79_tok = (
        os.environ.get("LC79_TOKEN")
        or os.environ.get("TOKEN")
        or os.environ.get("TELEGRAM_BOT_TOKEN")
        or ""
    ).strip()
    betvip_tok = (os.environ.get("BETVIP_TOKEN") or "").strip()

    if lc79_tok:
        bots.append(("LC79", {"GAME_KIND": "lc79", "TOKEN": lc79_tok, "LC79_TOKEN": lc79_tok}))
    if betvip_tok:
        bots.append(("BETVIP", {"GAME_KIND": "betvip", "TOKEN": betvip_tok, "BETVIP_TOKEN": betvip_tok}))
    return bots


def _handle_signal(signum, frame) -> None:
    stop_event.set()
    for name, proc in list(procs.items()):
        if proc.poll() is None:
            print(f"[main] Stopping {name}...", flush=True)
            proc.terminate()


def main() -> None:
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    _start_health_server()

    targets = _configured_bots()
    if not targets:
        print("[main] ERROR: Chưa cấu hình TOKEN/LC79_TOKEN hoặc BETVIP_TOKEN!", flush=True)
        sys.exit(1)

    for name, env in targets:
        procs[name] = _spawn(name, env)

    while not stop_event.is_set():
        for name, env in targets:
            proc = procs.get(name)
            if proc is None or proc.poll() is not None:
                code = proc.returncode if proc else None
                print(f"[main] {name} exited (code={code}), restarting in 5s...", flush=True)
                time.sleep(5)
                if not stop_event.is_set():
                    procs[name] = _spawn(name, env)
        time.sleep(2)

    for proc in procs.values():
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    main()
