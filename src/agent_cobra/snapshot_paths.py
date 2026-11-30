"""Path policy shared by the Git snapshot producer and the review host."""

import unicodedata

MAX_PATH_CHARS = 500
_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}
_PRIVATE_DIRECTORIES = {".git", ".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker"}
_PRIVATE_NAMES = {
    ".git-credentials", ".netrc", ".npmrc", ".pypirc",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "credentials", "credentials.json", "credentials.toml",
    "secrets.json", "secrets.toml", "secrets.yaml", "secrets.yml",
}
_PRIVATE_SUFFIXES = (".key", ".pem", ".p12", ".pfx")


def snapshot_path_allowed(path: str) -> bool:
    """Accept only literal, unambiguous repo-relative names with no private components."""
    if not 0 < len(path) <= MAX_PATH_CHARS or any(c in path for c in "\\:%∕⁄⧸"):
        return False
    if unicodedata.normalize("NFKC", path) != path:
        return False
    if any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in path):
        return False
    for part in path.split("/"):
        name = part.casefold()
        if not part or part in {".", ".."} or part.endswith((".", " ")):
            return False
        if name in _PRIVATE_DIRECTORIES or name in _PRIVATE_NAMES or name.endswith(_PRIVATE_SUFFIXES):
            return False
        if (name == ".env" or name.startswith(".env.")) and name not in _ENV_TEMPLATES:
            return False
    return True
