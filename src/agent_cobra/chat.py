import os
from functools import partial
from urllib.parse import urlsplit

import httpx
from ollama import Client, ResponseError


MAX_REMOTE_MESSAGES = 19


def main() -> None:
    remote_url = os.getenv("COBRA_CHAT_URL", "").strip()
    if remote_url:
        try:
            url = urlsplit(remote_url)
            if (
                url.scheme != "https" or not url.hostname or url.username is not None
                or url.path not in ("", "/") or url.query or url.fragment
            ):
                raise ValueError
        except ValueError:
            raise SystemExit("Set COBRA_CHAT_URL to the HTTPS tunnel base URL, without /chat.") from None
        token = os.getenv("COBRA_CHAT_TOKEN", "")
        if not token:
            raise SystemExit("Set COBRA_CHAT_TOKEN to the token provided by your host.")

        reply = partial(remote_reply, remote_url, token)
        print("Cobra remote chat", flush=True)
    else:
        client = ollama_client()
        model = os.environ["OLLAMA_MODEL"]

        def local_reply(messages: list[dict[str, str]]) -> str:
            return client.chat(model=model, messages=messages).message.content or ""

        reply = local_reply

    messages: list[dict[str, str]] = []

    while True:
        try:
            prompt = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not prompt or prompt == "/quit":
            break

        history = messages[-(MAX_REMOTE_MESSAGES - 1):] if remote_url else messages
        turn = [*history, {"role": "user", "content": prompt}]
        try:
            answer = reply(turn)
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            if status == 401:
                print("Cobra: Check that COBRA_CHAT_TOKEN matches the host.")
            elif status == 404:
                print("Cobra: Remote chat is unavailable. Ask the host to check the URL and enable /chat.")
            else:
                print(f"Cobra: The chat request failed (HTTP {status}).")
            continue
        except (ConnectionError, httpx.RequestError, ResponseError, ValueError):
            target = "your host's Cobra URL" if remote_url else "your local Ollama server and model"
            print(f"Cobra: Chat request failed. Check {target}.")
            continue
        messages = [*turn, {"role": "assistant", "content": answer}]
        print(f"Cobra: {answer}")


def ollama_client(*, timeout: float = 90.0) -> Client:
    return Client(host=os.environ["OLLAMA_BASE_URL"], timeout=timeout)


def remote_reply(url: str, token: str, messages: list[dict[str, str]]) -> str:
    response = httpx.post(
        f"{url.rstrip('/')}/chat",
        headers={"Authorization": f"Bearer {token}"},
        json={"messages": messages},
        timeout=100.0,
        follow_redirects=False,
    )
    response.raise_for_status()
    payload = response.json()
    answer = payload.get("reply") if isinstance(payload, dict) else None
    if not isinstance(answer, str):
        raise ValueError("Expected a chat reply")
    return answer


if __name__ == "__main__":
    main()
