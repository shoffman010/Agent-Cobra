import json
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import HTTPServer
from unittest.mock import MagicMock, Mock

import pytest

from agent_cobra import api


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
