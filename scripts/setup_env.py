import os
import re
from secrets import token_hex


def main() -> None:
    if os.path.islink(".env"):
        raise SystemExit(".env must be a regular file, not a symbolic link.")

    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(".env", flags, 0o600)
    with os.fdopen(fd, "r+", encoding="utf-8") as config:
        if os.name == "posix":
            os.fchmod(config.fileno(), 0o600)
        existing = config.read()
        keys = set(re.findall(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=", existing, re.M))
        defaults = {
            "OLLAMA_BASE_URL": "http://127.0.0.1:11434",
            "OLLAMA_MODEL": "qwen3-coder:30b",
            "COBRA_URL": "",
            "COBRA_CHAT_URL": "",
            "COBRA_CHAT_TOKEN": "",
        }
        missing = [f"{key}={value}\n" for key, value in defaults.items() if key not in keys]
        if "COBRA_TOKEN" not in keys:
            missing.append(f"COBRA_TOKEN={token_hex(32)}\n")
        if missing:
            if existing and not existing.endswith("\n"):
                config.write("\n")
            config.writelines(missing)


if __name__ == "__main__":
    main()
