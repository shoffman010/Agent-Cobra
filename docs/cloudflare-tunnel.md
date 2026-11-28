# Cloudflare Tunnel

A Cloudflare Tunnel gives a local service a public HTTPS URL. You don't need to open ports or
use Tailscale. We use it so anyone (GitHub Actions runners, teammates, a demo laptop) can reach
the Ollama server running on the Mac.

```
client ──HTTPS──▶ Cloudflare ──▶ cloudflared (on the Mac) ──▶ Ollama :11434
```

## 1. Install cloudflared (on the Mac running Ollama)

```bash
brew install cloudflared
```

Other platforms: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/

## 2a. Quick tunnel (no account, good for the hackathon)

```bash
cloudflared tunnel --url http://localhost:11434 --http-host-header localhost:11434
```

This prints a URL like `https://random-words.trycloudflare.com`. The URL changes every time you
restart the tunnel.

`--http-host-header` is needed because Ollama rejects requests whose `Host` header isn't localhost.

## 2b. Named tunnel (stable URL, needs a domain on Cloudflare)

```bash
cloudflared tunnel login
cloudflared tunnel create agent-cobra
cloudflared tunnel route dns agent-cobra ollama.example.com
cloudflared tunnel run --url http://localhost:11434 --http-host-header localhost:11434 agent-cobra
```

## 3. Test it

```bash
curl https://<tunnel-url>/api/tags     # lists installed models
```

From Python, point the client at the tunnel instead of the Tailscale address:

```python
import os
from ollama import Client

client = Client(host=os.environ["OLLAMA_HOST"])  # e.g. https://random-words.trycloudflare.com
```

## 4. Use it from GitHub Actions (optional)

Repo → Settings → Secrets and variables → Actions → New repository secret:
`OLLAMA_HOST` = your tunnel URL. A workflow step can then use `${{ secrets.OLLAMA_HOST }}`.

## Security note

Anyone with the URL can use the model, because Ollama has no authentication. Keep the URL
private, stop the tunnel when you don't need it, or put it behind
[Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/applications/) if you use a
named tunnel.
