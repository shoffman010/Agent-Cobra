import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from secrets import compare_digest

from httpx import HTTPError
from ollama import ResponseError

from .chat import MAX_REMOTE_MESSAGES, ollama_client
from .review.schema import BASE_FINDING_PROPERTIES, SIDES
from .review.validation import parse_review

PROMPT_PATH = (
    Path(__file__).resolve().parent
    / "prompts"
    / "code_review.md"
)

REVIEW_SYSTEM_PROMPT = PROMPT_PATH.read_text(encoding="utf-8")

def finding_schema(inline: bool) -> dict:
    """Build the JSON Schema for an inline or general finding."""
    properties = dict(BASE_FINDING_PROPERTIES)

    if inline:
        properties["path"] = {"type": "string", "maxLength": 1000}
        properties["line"] = {"type": "integer", "minimum": 1}
        properties["side"] = {"type": "string", "enum": SIDES}

    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "review": {
            "type": "string",
            "maxLength": 5000,
        },
        "inline_findings": {
            "type": "array",
            "maxItems": 20,
            "items": finding_schema(inline=True),
        },
    },
    "required": [
        "review",
        "inline_findings",
    ],
    "additionalProperties": False,
}



def chat_messages(payload: object) -> list[dict[str, str]] | None:
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if (
        not isinstance(messages, list)
        or not 1 <= len(messages) <= MAX_REMOTE_MESSAGES
        or len(messages) % 2 == 0
    ):
        return None

    validated = []
    for index, message in enumerate(messages):
        role = "user" if index % 2 == 0 else "assistant"
        if not isinstance(message, dict) or message.get("role") != role:
            return None

        content = message.get("content")
        if not isinstance(content, str) or not content.strip() or len(content) > 8_000:
            return None

        validated.append({"role": role, "content": content})

    return validated


def main() -> None:
    client = ollama_client()

    model = os.getenv("OLLAMA_MODEL", "").strip()
    if not model:
        raise ValueError("Set OLLAMA_MODEL in .env")

    token = os.getenv("COBRA_TOKEN", "")
    if not token:
        raise ValueError("Set COBRA_TOKEN in .env")

    chat_token = os.getenv("COBRA_CHAT_TOKEN", "")
    if chat_token and compare_digest(chat_token.encode(), token.encode()):
        raise ValueError("Use different values for COBRA_CHAT_TOKEN and COBRA_TOKEN.")

    expected = {"/review": f"Bearer {token}".encode()}
    if chat_token:
        expected["/chat"] = f"Bearer {chat_token}".encode()

    class ReviewHandler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(10)

        def do_POST(self) -> None:
            if self.path not in expected:
                self.send_error(404)
                return

            authorization = self.headers.get("Authorization", "").encode()
            if not compare_digest(authorization, expected[self.path]):
                self.send_error(401)
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.send_error(400, "Invalid Content-Length")
                return

            if not 0 < length <= 320_000:
                self.send_error(413, "Expected a body of up to 320000 bytes")
                return

            try:
                raw_body = self.rfile.read(length)
                if len(raw_body) != length:
                    self.send_error(400, "Incomplete request body")
                    return
                payload = json.loads(raw_body)
            except (ValueError, TimeoutError, RecursionError):
                self.send_error(400, "Invalid JSON body")
                return

            changed_files: set[str] = set()

            if self.path == "/chat":
                messages = chat_messages(payload)
                if messages is None:
                    self.send_error(
                        400,
                        "Expected alternating chat messages ending with a user turn",
                    )
                    return

                options = {"num_predict": 512}
                output_format = None
                response_field = "reply"
            else:
                if not isinstance(payload, dict):
                    self.send_error(400, "Expected a JSON object")
                    return

                diff = payload.get("diff")
                if not isinstance(diff, str) or not diff.strip() or len(diff) > 50_000:
                    self.send_error(
                        400,
                        "Expected a nonempty diff of up to 50000 characters",
                    )
                    return

                pr_title = payload.get("pr_title", "")
                pr_body = payload.get("pr_body")
                repository = payload.get("repository", "")
                pr_number = payload.get("pr_number")
                files = payload.get("files", [])

                if not isinstance(pr_title, str) or len(pr_title) > 500:
                    self.send_error(400, "Invalid PR title")
                    return

                if pr_body is None:
                    pr_body = ""
                if not isinstance(pr_body, str) or len(pr_body) > 10_000:
                    self.send_error(400, "Invalid PR description")
                    return

                if not isinstance(repository, str) or not repository or len(repository) > 250:
                    self.send_error(400, "Invalid repository name")
                    return

                if (
                    isinstance(pr_number, bool)
                    or not isinstance(pr_number, int)
                    or pr_number < 1
                ):
                    self.send_error(400, "Invalid PR number")
                    return

                if (
                    not isinstance(files, list)
                    or len(files) > 500
                    or any(
                        not isinstance(path, str) or not path or len(path) > 1000
                        for path in files
                    )
                ):
                    self.send_error(400, "Invalid changed files list")
                    return

                changed_files = set(files)

                review_context = {
                    "pr_title": pr_title,
                    "pr_description": pr_body,
                    "diff": diff,
                }

                messages = [
                    {
                        "role": "system",
                        "content": REVIEW_SYSTEM_PROMPT,
                    },
                    {
                        "role": "user",
                        "content": json.dumps(review_context, ensure_ascii=False),
                    },
                ]

                options = {"temperature": 0, "num_predict": 4096}
                output_format = REVIEW_SCHEMA
                response_field = "review"

            try:
                answer = client.chat(
                    model=model,
                    messages=messages,
                    options=options,
                    format=output_format,
                ).message
            except (ConnectionError, HTTPError, ResponseError, ValueError):
                self.send_error(502, "Ollama request failed")
                return

            reply = (answer.content or "").strip()
            if not reply:
                self.send_error(502, "Ollama returned an empty response")
                return

            if response_field == "review":
                review = parse_review(reply, changed_files)
                if review is None:
                    self.send_error(502, "Ollama returned invalid review JSON")
                    return
                response_data = review
            else:
                response_data = {"reply": reply}

            body = json.dumps(response_data, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with HTTPServer(("127.0.0.1", 8080), ReviewHandler) as server:
        print("Cobra API listening on http://127.0.0.1:8080", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
