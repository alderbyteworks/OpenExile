"""Minimal OpenRouter chat client (stdlib only).

The key comes from the OPENROUTER_API_KEY environment variable, or from a
`.env` file beside this module. `.env` is git-ignored; never commit the key.
Optional overrides: OPENROUTER_MODEL, OPENROUTER_BASE_URL.
"""
import json
import os
from pathlib import Path
import urllib.error
import urllib.request
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
DEFAULT_MODEL = "anthropic/claude-sonnet-4.5"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
SYSTEM_PROMPT = (
    "You are a concise Path of Exile 2 assistant inside the OpenExile. "
    "Help with builds, crafting, items, regex search strings and campaign routing. "
    "Say when you are unsure; game data may have changed since your training."
)


class OpenRouterError(RuntimeError):
    pass


def _load_dotenv(path=ROOT / ".env"):
    values = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            values[name.strip().removeprefix("export ").strip()] = value.strip().strip("'\"")
    except OSError:
        pass
    return values


def setting(name, default=None):
    return os.environ.get(name) or _load_dotenv().get(name) or default


def configured():
    return bool(setting("OPENROUTER_API_KEY"))


def chat(messages, model=None, timeout=60):
    """Send OpenAI-style messages; return the assistant reply text."""
    key = setting("OPENROUTER_API_KEY")
    if not key:
        raise OpenRouterError("OPENROUTER_API_KEY is not set (env var or .env file).")
    body = json.dumps({
        "model": model or setting("OPENROUTER_MODEL", DEFAULT_MODEL),
        "messages": messages,
    }).encode()
    endpoint = setting("OPENROUTER_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    url = urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment:
        raise OpenRouterError("Configure an HTTPS endpoint before sending your API key.")
    request = urllib.request.Request(
        endpoint + "/chat/completions",
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "X-Title": "OpenExile",
        },
    )
    try:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:500]
        raise OpenRouterError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise OpenRouterError(f"Network error: {exc}") from exc
    try:
        return data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError) as exc:
        raise OpenRouterError(f"Unexpected response: {str(data)[:500]}") from exc


def ask(prompt, history=None, model=None):
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, *(history or []),
                {"role": "user", "content": prompt}]
    return chat(messages, model=model)


if __name__ == "__main__":
    import sys
    print(ask(" ".join(sys.argv[1:]) or "Reply with OK."))
