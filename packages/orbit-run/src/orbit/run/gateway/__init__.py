"""Model gateway: controlled egress for evaluated-agent model traffic.

Its only interface to a sandbox is a reachable base URL plus a per-episode bearer
token. It must never import a provider (Constitution II): wiring the route into a
sandbox is the provider's plumbing job.
"""

import hashlib
import json
from typing import Any

# DeepSeek exposes the same hosted network tools in all three of its API dialects.
DEEPSEEK_WEB_TOOLS = frozenset({"deepseek_web_search", "deepseek_read_url"})


def request_digest(payload: dict[str, Any], path: str | None = None) -> str:
    """Digest of the authoritative request: its body, plus its path when that varies.

    A Gemini path names the method, so the same body sent to ``generateContent`` and to
    ``streamGenerateContent`` is two requests, and neither may be replayed as the other.
    """
    body = json.dumps(payload, sort_keys=True).encode()
    return hashlib.sha256(body if path is None else path.encode() + b"\n" + body).hexdigest()
