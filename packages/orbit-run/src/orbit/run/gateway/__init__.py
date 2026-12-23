"""Model gateway: controlled egress for evaluated-agent model traffic.

Its only interface to a sandbox is a reachable base URL plus a per-episode bearer
token. It must never import a provider (Constitution II): wiring the route into a
sandbox is the provider's plumbing job.
"""

# DeepSeek exposes the same hosted network tools in all three of its API dialects.
DEEPSEEK_WEB_TOOLS = frozenset({"deepseek_web_search", "deepseek_read_url"})
