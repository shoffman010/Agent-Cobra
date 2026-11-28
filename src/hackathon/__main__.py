from ollama import Client

client = Client(host="https://stevens-macbook-pro.taila78093.ts.net:8443")

response = client.chat(
    model="qwen3-coder:30b",
    messages=[{"role": "user", "content": "Reply with OK."}],
)

print(response.message.content)