"""Receive a session from the Edge window opened for a user-directed login."""

import http.client
import json
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit

import library_booking as booking


LOGIN_CHECK = """(() => {
    if (document.readyState === 'loading') return 'loading';
    if (document.querySelector('#login-form, input[name="captcha"], input[type="password"]'))
        return 'login';
    if (document.querySelector('#booking_date[data-userid]') &&
        document.querySelector('meta[name="csrf-token"]')) return 'ready';
    return 'page';
})()"""


def edge_path():
    for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        folder = os.environ.get(variable)
        if folder:
            edge = Path(folder) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if edge.is_file():
                return edge
    raise booking.LoginError("找不到 Microsoft Edge，可使用「手动导入」连接已登录的会话。")


def targets(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.request("GET", "/json/list")
        response = conn.getresponse()
        return json.loads(response.read()) if response.status == 200 else []
    finally:
        conn.close()


class DevTools:
    def __init__(self, websocket, port, path):
        self.socket = websocket.create_connection(
            f"ws://127.0.0.1:{port}{path}", timeout=1, suppress_origin=True,
            http_no_proxy=["127.0.0.1"],
        )
        self.sequence = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.socket.close(timeout=0.1)

    def send(self, method, params=None):
        self.sequence += 1
        self.socket.send(json.dumps({
            "id": self.sequence, "method": method, "params": params or {},
        }))

    def call(self, method, params=None):
        self.send(method, params)
        deadline = monotonic() + 2
        while monotonic() < deadline:
            message = json.loads(self.socket.recv())
            if message.get("id") == self.sequence:
                if "error" in message:
                    raise ConnectionError("Edge did not complete the browser command")
                return message.get("result", {})
        raise TimeoutError()


def wait_for_session(websocket, port, stop, process, url, deadline):
    expected = urlsplit(url)
    navigated_from = set()
    while not stop.is_set() and monotonic() < deadline and process.poll() is None:
        try:
            for target in targets(port):
                current = urlsplit(target.get("url", ""))
                socket = urlsplit(target.get("webSocketDebuggerUrl", ""))
                if (
                    target.get("type") != "page"
                    or (current.scheme, current.netloc) != (expected.scheme, expected.netloc)
                    or not socket.path.startswith("/devtools/page/")
                ):
                    continue
                with DevTools(websocket, port, socket.path) as tab:
                    state = tab.call("Runtime.evaluate", {
                        "expression": LOGIN_CHECK, "returnByValue": True,
                    }).get("result", {}).get("value")
                    if current.path == expected.path and state == "ready":
                        result = tab.call("Network.getCookies", {"urls": [url]})
                        cookies = booking.parse_cookie("; ".join(
                            f"{cookie['name']}={cookie['value']}"
                            for cookie in result.get("cookies", [])
                            if cookie["name"] in booking.KEYS
                        ))
                        return None if stop.is_set() else cookies
                    if (
                        state in ("ready", "page")
                        and current.path != expected.path
                        and current.path not in navigated_from
                    ):
                        navigated_from.add(current.path)
                        tab.call("Page.navigate", {"url": url})
        except (booking.LoginError, OSError, http.client.HTTPException,
                websocket.WebSocketException, ValueError):
            pass  # The tab may be changing while authentication redirects.
        stop.wait(0.5)
    return None


def browser_session(stop, url=booking.BASE + booking.PAGE):
    """Open the official sign-in page and return only its approved session cookies."""
    try:
        import websocket
    except ImportError:
        raise booking.LoginError("浏览器登录组件不可用，请使用「手动导入」。") from None

    if stop.is_set():
        return None
    with TemporaryDirectory(prefix="xmum-edge-", ignore_cleanup_errors=True) as folder:
        process = subprocess.Popen(
            [str(edge_path()), f"--user-data-dir={folder}", "--remote-debugging-port=0",
             "--remote-debugging-address=127.0.0.1", "--no-first-run",
             "--no-default-browser-check", "--disable-sync", "--new-window", url],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        port = None
        socket_path = ""
        try:
            ready_file = Path(folder) / "DevToolsActivePort"
            startup_deadline = monotonic() + 15
            while not stop.is_set() and process.poll() is None and monotonic() < startup_deadline:
                try:
                    lines = ready_file.read_text(encoding="ascii").splitlines()
                    if len(lines) >= 2 and lines[1].startswith("/devtools/browser/"):
                        port, socket_path = int(lines[0]), lines[1]
                        break
                except (OSError, ValueError):
                    pass
                stop.wait(0.1)
            if stop.is_set():
                return None
            if not port:
                raise booking.LoginError("Edge 登录窗口未就绪，可使用「手动导入」。")
            return wait_for_session(websocket, port, stop, process, url, monotonic() + 180)
        finally:
            if process.poll() is None:
                if port:
                    try:
                        with DevTools(websocket, port, socket_path) as browser:
                            browser.send("Browser.close")
                        process.wait(timeout=3)
                    except (OSError, subprocess.TimeoutExpired, websocket.WebSocketException):
                        pass
                if process.poll() is None:
                    try:
                        process.terminate()
                        process.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
