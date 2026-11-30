"""Review dashboard and controls on a separate loopback listener."""

import json
import re
import webbrowser
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from threading import Thread

from .review.jobs import ReviewJobs

PORT = 8081
CANCEL_PATH = re.compile(r"/control/jobs/([a-f0-9]{32})/cancel")
ASSETS = Path(__file__).with_name("monitor_assets")
ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/monitor.css": ("monitor.css", "text/css; charset=utf-8"),
    "/monitor.js": ("monitor.js", "text/javascript; charset=utf-8"),
}


@contextmanager
def serve_monitor(
    jobs: ReviewJobs, *, enabled: bool, review_auth: bytes, open_browser: bool = False,
):
    if not enabled:
        yield
        return

    handler = partial(MonitorHandler, jobs, review_auth, token_urlsafe(32))
    with HTTPServer(("127.0.0.1", PORT), handler) as server:
        worker = Thread(target=server.serve_forever, name="cobra-monitor", daemon=True)
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Cobra monitor: {url}", flush=True)
        worker.start()
        try:
            if open_browser:
                Thread(target=_open_browser, args=(url,), daemon=True).start()
            yield
        finally:
            server.shutdown()
            worker.join()


def _open_browser(url: str) -> None:
    try:
        if webbrowser.open_new(url):
            return
    except (OSError, webbrowser.Error):
        pass
    print(f"Open the Cobra monitor at {url}", flush=True)


class MonitorHandler(BaseHTTPRequestHandler):
    def __init__(self, jobs, review_auth, control_token, request, client_address, server):
        self.jobs = jobs
        self.review_auth = review_auth
        self.control_token = control_token
        super().__init__(request, client_address, server)

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(2)

    def do_GET(self) -> None:
        if self.headers.get("Host") != self.local_host:
            self.send_error(403)
            return

        if self.path == "/state":
            self.send_json(200, {**self.jobs.monitor_snapshot(), "control_token": self.control_token})
            return
        elif self.path in ROUTES:
            name, content_type = ROUTES[self.path]
            body = (ASSETS / name).read_bytes()
        else:
            self.send_error(404)
            return

        self.send_body(200, body, content_type)

    def do_POST(self) -> None:
        if self.headers.get("Host") != self.local_host or not self.control_authorized():
            self.send_error(403)
            return

        if self.path == "/control/stop":
            self.jobs.pause()
            self.send_json(200, {"paused": True})
        elif self.path == "/control/resume":
            self.jobs.resume()
            self.send_json(200, {"paused": False})
        elif match := CANCEL_PATH.fullmatch(self.path):
            state = self.jobs.cancel(match[1])
            if state is None:
                self.send_error(404, "Unknown or expired review job")
                return
            status = {"cancelled": 200, "cancelling": 202}.get(state, 409)
            self.send_json(status, {"status": state})
        else:
            self.send_error(404)

    @property
    def local_host(self) -> str:
        return f"127.0.0.1:{self.server.server_port}"

    def control_authorized(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            authorization = self.headers.get("Authorization", "").encode()
            return compare_digest(authorization, self.review_auth)
        token = self.headers.get("X-Cobra-Control", "").encode()
        return origin == f"http://{self.local_host}" and compare_digest(token, self.control_token.encode())

    def send_json(self, status: int, data: dict) -> None:
        self.send_body(status, json.dumps(data).encode(), "application/json")

    def send_body(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass
