"""Read-only dashboard served on a separate loopback listener."""

import json
import webbrowser
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

from .review.jobs import ReviewJobs

PORT = 8081
ASSETS = Path(__file__).with_name("monitor_assets")
ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/monitor.css": ("monitor.css", "text/css; charset=utf-8"),
    "/monitor.js": ("monitor.js", "text/javascript; charset=utf-8"),
}


@contextmanager
def serve_monitor(jobs: ReviewJobs, *, enabled: bool, open_browser: bool = False):
    if not enabled:
        yield
        return

    with HTTPServer(("127.0.0.1", PORT), partial(MonitorHandler, jobs)) as server:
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
    def __init__(self, jobs, request, client_address, server):
        self.jobs = jobs
        super().__init__(request, client_address, server)

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(2)

    def do_GET(self) -> None:
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            self.send_error(403)
            return

        if self.path == "/state":
            body = json.dumps(self.jobs.monitor_snapshot()).encode()
            content_type = "application/json"
        elif self.path in ROUTES:
            name, content_type = ROUTES[self.path]
            body = (ASSETS / name).read_bytes()
        else:
            self.send_error(404)
            return

        self.send_response(200)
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
