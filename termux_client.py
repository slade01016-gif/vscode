#!/usr/bin/env python3
"""
─────────────────────────────────────────────────────────────
 NIM Studio — Termux Client
─────────────────────────────────────────────────────────────
 This script runs on YOUR device (Termux / Linux).
 It connects to the NIM Studio server and lets the web
 terminal control a real bash shell on this device.

 Install deps:
   pip install websocket-client

 Run:
   python3 termux_client.py
   python3 termux_client.py ws://your-server-ip:5001

 Your unique key is saved in ~/.vsterminal_key
─────────────────────────────────────────────────────────────
"""

import os
import sys
import uuid
import json
import time
import select
import struct
import threading
import subprocess

try:
    import websocket          # pip install websocket-client
except ImportError:
    print("[✗] Missing: pip install websocket-client")
    sys.exit(1)

try:
    import pty
    import fcntl
    import termios
    HAS_PTY = True
except ImportError:
    HAS_PTY = False          # Windows / unusual environments

# ── Config ────────────────────────────────────────────────
KEY_FILE      = os.path.expanduser("~/.vsterminal_key")
DEFAULT_SERVER = "ws://localhost:5001"
RECONNECT_SEC  = 5


# ── Key management ────────────────────────────────────────
def get_or_create_key() -> str:
    if os.path.exists(KEY_FILE):
        key = open(KEY_FILE).read().strip()
        if len(key) >= 8:
            return key
    key = uuid.uuid4().hex[:20]
    with open(KEY_FILE, "w") as f:
        f.write(key)
    try:
        os.chmod(KEY_FILE, 0o600)
    except Exception:
        pass
    return key


# ── PTY shell ─────────────────────────────────────────────
class ShellSession:
    """Wraps a bash PTY session."""

    def __init__(self):
        self.master_fd = None
        self.proc      = None

    def start(self):
        if not HAS_PTY:
            return False
        self.master_fd, slave_fd = pty.openpty()
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", 24, 80, 0, 0))
        except Exception:
            pass
        env = os.environ.copy()
        env["TERM"]      = "xterm-256color"
        env["COLORTERM"] = "truecolor"
        shell = os.environ.get("SHELL", "")
        for candidate in [shell, "/data/data/com.termux/files/usr/bin/bash",
                          "/bin/bash", "/usr/bin/bash", "/bin/sh"]:
            if candidate and os.path.exists(candidate):
                shell = candidate
                break
        try:
            self.proc = subprocess.Popen(
                [shell],
                stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
                preexec_fn=os.setsid,
                close_fds=True,
                env=env,
            )
        except Exception as e:
            print(f"[✗] Could not start shell: {e}")
            os.close(slave_fd)
            os.close(self.master_fd)
            return False
        os.close(slave_fd)
        return True

    def resize(self, rows: int, cols: int):
        if self.master_fd is None:
            return
        try:
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", rows, cols, 0, 0))
        except Exception:
            pass

    def write(self, data: bytes):
        if self.master_fd is not None:
            try:
                os.write(self.master_fd, data)
            except Exception:
                pass

    def read_output(self, on_data):
        """Blocking loop: reads pty output and calls on_data(bytes)."""
        while self.proc and self.proc.poll() is None:
            try:
                r, _, _ = select.select([self.master_fd], [], [], 0.05)
                if r:
                    chunk = os.read(self.master_fd, 4096)
                    if chunk:
                        on_data(chunk)
            except Exception:
                break

    def stop(self):
        if self.proc:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                pass
        if self.master_fd is not None:
            try:
                os.close(self.master_fd)
            except Exception:
                pass
        self.proc = None
        self.master_fd = None


# ── WebSocket client ──────────────────────────────────────
class TermuxClient:

    def __init__(self, server_url: str, key: str):
        self.url   = server_url.rstrip("/") + f"/ws/termux/{key}"
        self.key   = key
        self.ws    = None
        self.shell = ShellSession()

    # Called once WS is open
    def _on_open(self, ws):
        print(f"[✓] Connected to server")
        print(f"    Enter this key in the web terminal:  {self.key}")
        print(f"    Waiting for browser to connect...")

        ok = self.shell.start()
        if not ok:
            ws.send("PTY not available on this system.\r\n")
            return

        # Background: read pty → send to server → browser
        def read_loop():
            def send(data: bytes):
                try:
                    ws.send(data.decode("utf-8", errors="replace"))
                except Exception:
                    pass
            self.shell.read_output(send)

        threading.Thread(target=read_loop, daemon=True).start()

    # Called for every message from the server (= browser input)
    def _on_message(self, ws, message):
        try:
            data = json.loads(message)
            if data.get("type") == "resize":
                self.shell.resize(
                    max(1, int(data.get("rows", 24))),
                    max(1, int(data.get("cols", 80))),
                )
                return
            raw = data.get("data", "")
        except (json.JSONDecodeError, KeyError, TypeError):
            raw = message

        if raw:
            self.shell.write(raw.encode() if isinstance(raw, str) else raw)

    def _on_close(self, ws, code, msg):
        print(f"[!] Server connection closed ({code}). Reconnecting in {RECONNECT_SEC}s...")
        self.shell.stop()

    def _on_error(self, ws, err):
        print(f"[✗] WebSocket error: {err}")

    def run_forever(self):
        while True:
            try:
                self.ws = websocket.WebSocketApp(
                    self.url,
                    on_open    = self._on_open,
                    on_message = self._on_message,
                    on_close   = self._on_close,
                    on_error   = self._on_error,
                )
                self.ws.run_forever(ping_interval=20, ping_timeout=10)
            except KeyboardInterrupt:
                print("\n[~] Stopped.")
                self.shell.stop()
                sys.exit(0)
            except Exception as e:
                print(f"[!] Error: {e}")
            print(f"[~] Reconnecting in {RECONNECT_SEC}s...")
            time.sleep(RECONNECT_SEC)


# ── Entry point ───────────────────────────────────────────
if __name__ == "__main__":
    server = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_SERVER
    # Accept http:// as well, auto-convert to ws://
    server = server.replace("http://", "ws://").replace("https://", "wss://")

    key = get_or_create_key()

    print("═" * 54)
    print("  NIM Studio — Termux Client")
    print("═" * 54)
    print(f"  Server  :  {server}")
    print(f"  Key     :  {key}")
    print(f"  Saved   :  {KEY_FILE}")
    print("═" * 54)
    print("  1. Open the web terminal on your browser")
    print("  2. Enter the key above when prompted")
    print("  3. Your Termux shell will appear in the browser")
    print("═" * 54)
    print()

    if not HAS_PTY:
        print("[⚠] PTY module unavailable — shell may not work correctly.")

    client = TermuxClient(server, key)
    client.run_forever()
