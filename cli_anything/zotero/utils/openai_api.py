from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


DEFAULT_API_URL = "https://api.openai.com/v1/chat/completions"
USER_AGENT = "cli-anything-zotero/0.7.0"

_AUTH_SCHEME_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[^\s\"'<>]+")
_KEY_PREFIX_RE = re.compile(r"\b(?:sk|rk|pk|ak|ghp|gho|glpat|xox[baprs])-[A-Za-z0-9_-]{6,}\b")
_KV_SECRET_RE = re.compile(
    r"(?i)\b((?:proxy[_-]|x[_-])?authorization|(?:x[_-])?api[_-]?key|(?:client[_-])?secret|"
    r"(?:access[_-]|refresh[_-]|id[_-])?token|passw(?:or)?d|credentials?|set[_-]cookie|cookie|bearer|private[_-]key)"
    r"([\"']?\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;}\"'&]+)"
)
_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\"'<>]+")
_MAX_ERROR_CHARS = 300


def redact_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return raw
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw.split("?", 1)[0] + ("?<redacted>" if "?" in raw else "")
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if (host and port is not None) else (host or parsed.netloc.rsplit("@", 1)[-1])
    path, has_q = (parsed.path.split("?", 1)[0], True) if "?" in parsed.path else (parsed.path, bool(parsed.query or "?" in raw))
    rebuilt = urllib.parse.urlunsplit((parsed.scheme, netloc, path, "<redacted>" if has_q else "", ""))
    return f"{rebuilt.split('#', 1)[0]}?<redacted>" if (has_q and "?" not in rebuilt) else rebuilt


def _scrub_text(text: str, *, api_key: str = "") -> str:
    cleaned = text or ""
    if api_key:
        cleaned = cleaned.replace(api_key, "<redacted>")
    cleaned = _URL_RE.sub(lambda m: redact_url(m.group(0)), cleaned)
    cleaned = _AUTH_SCHEME_RE.sub(r"\1 <redacted>", cleaned)
    cleaned = _KEY_PREFIX_RE.sub("<redacted>", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1\2<redacted>", cleaned)
    return cleaned


def _redact_error_detail(raw: str, *, api_key: str = "") -> str:
    text = (raw or "").strip()
    if not text:
        return "empty error response"
    scrubbed = _scrub_text(text, api_key=api_key)
    return scrubbed[:_MAX_ERROR_CHARS] + "...<truncated>" if len(scrubbed) > _MAX_ERROR_CHARS else scrubbed


def _extract_text(response_payload: dict[str, Any]) -> str:
    """Extract text from a Chat Completions API response."""
    # Chat Completions format
    choices = response_payload.get("choices")
    if choices and isinstance(choices, list):
        message = choices[0].get("message", {})
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()

    # Responses API format (legacy fallback)
    output_text = response_payload.get("output_text")
    if isinstance(output_text, str) and output_text.strip():
        return output_text.strip()

    parts: list[str] = []
    for item in response_payload.get("output", []) or []:
        if not isinstance(item, dict):
            continue
        for content_item in item.get("content", []) or []:
            if not isinstance(content_item, dict):
                continue
            text = content_item.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
    return "\n\n".join(parts).strip()


def create_text_response(
    *,
    api_key: str,
    model: str,
    instructions: str,
    input_text: str,
    timeout: int = 60,
) -> dict[str, Any]:
    api_url = os.environ.get("CLI_ANYTHING_ZOTERO_OPENAI_URL", "").strip() or DEFAULT_API_URL
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": input_text},
        ],
    }
    request = urllib.request.Request(
        api_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response_payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        detail = _redact_error_detail(body, api_key=api_key)
        raise RuntimeError(f"OpenAI API returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        detail = _redact_error_detail(str(exc), api_key=api_key)
        raise RuntimeError(f"OpenAI API request failed: {detail}") from exc

    answer = _extract_text(response_payload)
    if not answer:
        raise RuntimeError("OpenAI API returned no text output")
    return {
        "response_id": response_payload.get("id"),
        "answer": answer,
        "raw": response_payload,
    }
