import os

from ollama import Client


def ollama_client() -> Client:
    return Client(host=os.environ["OLLAMA_BASE_URL"], timeout=90.0)


def main() -> None:
    client = ollama_client()
    model = os.environ["OLLAMA_MODEL"]
    messages = []

    while True:
        try:
            prompt = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not prompt or prompt == "/quit":
            break

        messages.append({"role": "user", "content": prompt})
        answer = client.chat(model=model, messages=messages).message
        messages.append({"role": "assistant", "content": answer.content or ""})
        print(f"Cobra: {answer.content or ''}")


if __name__ == "__main__":
    main()
