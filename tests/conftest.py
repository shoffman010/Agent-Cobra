import json
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import HTTPServer
from unittest.mock import MagicMock, Mock

import pytest

from agent_cobra import api


@pytest.fixture(autouse=True)
def audit_dir(tmp_path, monkeypatch):
    """Write review audit files to a temporary folder, never into the repository."""
    directory = tmp_path / "audit"
    monkeypatch.setenv("COBRA_AUDIT_DIR", str(directory))
    monkeypatch.delenv("COBRA_AUDIT", raising=False)
    return directory


@pytest.fixture
def post_json(monkeypatch):
    def post(path, token, payload):
        # Capture the production handler and run one request on an ephemeral port.
        server_factory = MagicMock()
        with monkeypatch.context() as setup:
            setup.setattr(api, "HTTPServer", server_factory)
            setup.setattr(api, "print", Mock(), raising=False)
            api.main()
        _, handler = server_factory.call_args.args

        with HTTPServer(("127.0.0.1", 0), handler) as server:
            server.timeout = 5
            with ThreadPoolExecutor(max_workers=1) as executor:
                request = executor.submit(server.handle_request)
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=100)
                try:
                    connection.request(
                        "POST",
                        path,
                        body=json.dumps(payload),
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Content-Type": "application/json",
                        },
                    )
                    response = connection.getresponse()
                    status, body = response.status, response.read().decode()
                finally:
                    connection.close()
                request.result()
        return status, body

    return post


@pytest.fixture
def cobra_server(monkeypatch):
    from contextlib import contextmanager
    from queue import Queue

    @contextmanager
    def running():
        servers = Queue()
        bind = api.HTTPServer

        def ephemeral(address, handler):
            server = bind((address[0], 0), handler)
            servers.put(server)
            return server

        with monkeypatch.context() as setup:
            setup.setattr(api, "HTTPServer", ephemeral)
            setup.setattr(api, "print", Mock(), raising=False)
            with ThreadPoolExecutor(max_workers=1) as executor:
                task = executor.submit(api.main)
                server = servers.get(timeout=5)
                try:
                    yield server.server_port
                finally:
                    server.shutdown()
                    task.result(timeout=5)

    return running
