"""Dashboard smoke test: load every page in a real headless browser and report JS errors and failed requests.

Drives Microsoft Edge (or Chrome) headless over the DevTools protocol with the Python standard library only (no
browser library to install, nothing new for Smart App Control to block). For every page, in light and dark theme
and at desktop, tablet and phone width, it checks:
  - no uncaught JS exception, console.error or browser error log entry
  - no failed request and no HTTP status >= 400 from the dashboard
  - the page rendered (the main view has content and no "Could not load" error box)
  - no horizontal page scroll (the layout fits the width)

Run against the running bot (read-only: it only opens pages, never presses a button):
    .venv\\Scripts\\python.exe scripts\\dashboard_smoke.py
or against the mock backend (scripts\\dashboard_mock_server.py) with --url http://127.0.0.1:8765
Options: --url, --browser PATH, --wait SECONDS (per page, default 3), --pages overview,chart,...
Exit code 0 when every check passed, 1 otherwise. Localhost dashboards only (remote mode needs a login).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

PAGES = ["overview", "chart", "signals", "trades", "news", "settings", "system"]
VIEWPORTS = {"desktop": (1366, 900, False), "tablet": (820, 1180, True), "phone": (390, 844, True)}
THEMES = ["light", "dark"]
BROWSERS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]


# Minimal WebSocket client (RFC 6455), enough for the DevTools protocol ----------------------------------------
class WebSocket:
    def __init__(self, url: str, timeout: float = 30):
        u = urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1)
            if not chunk:
                raise ConnectionError("websocket handshake failed")
            head += chunk
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError(head.decode(errors="replace"))

    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("websocket closed")
            buf += chunk
        return buf

    def send(self, text: str) -> None:
        data = text.encode()
        head = bytearray([0x81])
        n = len(data)
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(bytes(head) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        message = b""
        while True:
            b1, b2 = self._recv_exact(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv_exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv_exact(8))[0]
            payload = self._recv_exact(n)
            opcode = b1 & 0x0F
            if opcode == 0x8:
                raise ConnectionError("websocket closed by the browser")
            if opcode in (0x9, 0xA):  # ping / pong: ignore
                continue
            message += payload
            if b1 & 0x80:
                return message.decode(errors="replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class DevTools:
    """One page target. ``call`` waits for its answer; events are collected in ``events``."""

    def __init__(self, ws_url: str):
        self.ws = WebSocket(ws_url)
        self.next_id = 0
        self.events: list[dict] = []

    def call(self, method: str, **params):
        self.next_id += 1
        my_id = self.next_id
        self.ws.send(json.dumps({"id": my_id, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == my_id:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg)

    def pump(self, seconds: float) -> None:
        """Collect events for ``seconds`` (the page keeps loading and polling meanwhile)."""
        end = time.monotonic() + seconds
        self.ws.sock.settimeout(0.2)
        try:
            while time.monotonic() < end:
                try:
                    msg = json.loads(self.ws.recv())
                except TimeoutError:
                    continue
                if "method" in msg:
                    self.events.append(msg)
        finally:
            self.ws.sock.settimeout(30)

    def evaluate(self, expr: str):
        r = self.call("Runtime.evaluate", expression=expr, returnByValue=True)
        return r.get("result", {}).get("value")


# Browser ---------------------------------------------------------------------------------------------------------
def find_browser(given: str | None) -> str:
    for path in ([given] if given else []) + BROWSERS + [shutil.which("msedge") or "", shutil.which("chrome") or ""]:
        if path and Path(path).exists():
            return path
    sys.exit("No Edge or Chrome found. Pass --browser PATH.")


def start_browser(exe: str, profile: Path) -> tuple[subprocess.Popen, int]:
    proc = subprocess.Popen([exe, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
                             "--no-first-run", "--no-default-browser-check", "--disable-extensions",
                             "--disable-gpu", "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    port_file = profile / "DevToolsActivePort"
    for _ in range(150):
        if port_file.exists():
            text = port_file.read_text().strip()
            if text:
                return proc, int(text.splitlines()[0])
        time.sleep(0.1)
    proc.kill()
    sys.exit("The browser did not open its DevTools port.")


def page_target(port: int) -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=10) as r:
        targets = json.load(r)
    for t in targets:
        if t.get("type") == "page":
            return t["webSocketDebuggerUrl"]
    req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)["webSocketDebuggerUrl"]


# Checks ------------------------------------------------------------------------------------------------------------
def problems_from_events(events: list[dict], base: str) -> list[str]:
    out = []
    requests: dict[str, str] = {}
    for e in events:
        m, p = e["method"], e.get("params", {})
        if m == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails", {})
            text = (d.get("exception") or {}).get("description") or d.get("text", "")
            out.append(f"JS exception: {text.splitlines()[0][:200] if text else d}")
        elif m == "Runtime.consoleAPICalled" and p.get("type") == "error":
            args = " ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args", []))
            out.append(f"console.error: {args[:200]}")
        elif m == "Log.entryAdded" and p.get("entry", {}).get("level") == "error":
            entry = p["entry"]
            out.append(f"browser error: {entry.get('text', '')[:200]} {entry.get('url', '')}")
        elif m == "Network.requestWillBeSent":
            requests[p["requestId"]] = p["request"]["url"]
        elif m == "Network.responseReceived":
            r = p["response"]
            if r.get("status", 0) >= 400 and r.get("url", "").startswith(base):
                out.append(f"HTTP {r['status']}: {r['url']}")
        elif m == "Network.loadingFailed" and not p.get("canceled"):
            url = requests.get(p["requestId"], "?")
            if "/api/stream" not in url:  # the SSE stream is cut on every navigation: expected
                out.append(f"request failed ({p.get('errorText')}): {url}")
    return sorted(set(out))


RENDER_CHECK = """(() => {
  const v = document.getElementById('view');
  const err = v ? [...v.querySelectorAll('.error-box')].map(e => e.textContent.trim()) : ['no #view'];
  const de = document.documentElement;
  return {text: v ? v.innerText.trim().length : 0, errors: err,
          overflow: de.scrollWidth - de.clientWidth,
          theme: getComputedStyle(document.body).backgroundColor,
          title: document.title};
})()"""


def check_page(dt: DevTools, base: str, page: str, wait: float) -> list[str]:
    dt.events.clear()
    dt.call("Page.navigate", url=f"{base}/#/{page}")
    dt.pump(wait)
    problems = problems_from_events(dt.events, base)
    info = dt.evaluate(RENDER_CHECK) or {}
    if info.get("text", 0) < 20:
        problems.append(f"page looks empty ({info.get('text', 0)} characters in the main view)")
    problems += [f"error box: {t[:160]}" for t in info.get("errors", [])]
    if info.get("overflow", 0) > 1:
        problems.append(f"horizontal scroll: page is {info['overflow']} px wider than the window")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default="http://127.0.0.1:8080")
    ap.add_argument("--browser")
    ap.add_argument("--wait", type=float, default=3.0, help="seconds per page (load plus first data)")
    ap.add_argument("--pages", default=",".join(PAGES))
    args = ap.parse_args()
    sys.stdout.reconfigure(errors="replace")  # page text can hold symbols the Windows console code page lacks
    base = args.url.rstrip("/")
    pages = [p.strip() for p in args.pages.split(",") if p.strip()]
    try:
        urllib.request.urlopen(base + "/api/health", timeout=10).close()
    except Exception as e:
        print(f"Dashboard not reachable at {base}: {e}")
        return 1

    exe = find_browser(args.browser)
    profile = Path(tempfile.mkdtemp(prefix="goldbot-smoke-"))
    proc, port = start_browser(exe, profile)
    failed = 0
    total = 0
    try:
        dt = DevTools(page_target(port))
        for domain in ("Page", "Runtime", "Log", "Network"):
            dt.call(f"{domain}.enable")
        print(f"Browser: {Path(exe).name}   Dashboard: {base}")
        for vp_name, (w, h, mobile) in VIEWPORTS.items():
            dt.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=1, mobile=mobile)
            for theme in THEMES:
                dt.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": theme}])
                print(f"\n{vp_name} {w}x{h}, {theme} theme")
                for page in pages:
                    total += 1
                    problems = check_page(dt, base, page, args.wait)
                    if problems:
                        failed += 1
                        print(f"  FAIL {page}")
                        for pr in problems:
                            print(f"       - {pr}")
                    else:
                        print(f"  ok   {page}")
        dt.ws.close()
    finally:
        proc.kill()
        proc.wait(timeout=10)
        shutil.rmtree(profile, ignore_errors=True)
    print(f"\n{total - failed} of {total} page checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
