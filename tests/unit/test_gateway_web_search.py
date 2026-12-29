"""The two MCP tools share the episode token and allowance, never the provider key."""

from __future__ import annotations

import asyncio
import json

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from pydantic import TypeAdapter

from orbit.core.taskspec import WebSearch
from orbit.core.trace import TransportEvent
from orbit.run.gateway import web_search
from orbit.run.gateway.server import Gateway
from orbit.run.gateway.session import GatewaySession
from orbit.run.recording import EpisodeRecording

pytestmark = pytest.mark.unit

URL = "https://www.example.org/article"
KEY = "test-only-provider-secret"
SEARCH = {"name": "web_search", "arguments": {"query": "find an article"}}
FETCH = {"name": "web_fetch", "arguments": {"url": URL}}


def message(method="tools/call", params=SEARCH):
    return {"jsonrpc": "2.0", "id": 42, "method": method, "params": params}


@pytest.fixture
async def gateway(tmp_path, monkeypatch):
    gateway = Gateway(host="127.0.0.1")
    await gateway.start()
    trace = EpisodeRecording(tmp_path).transport
    calls = []
    replies = []
    for provider in ("SERPER", "TAVILY"):
        monkeypatch.setenv(f"ORBIT_{provider}_API_KEY", KEY)

    async def reply(request):
        calls.append((request.headers, await request.json()))
        return replies.pop(0)

    app = web.Application()
    app.router.add_post("/", reply)
    original = web_search._request
    endpoints = []
    async with TestServer(app) as upstream, ClientSession() as client:

        def local(*args):
            endpoint, headers, payload = original(*args)
            endpoints.append(endpoint)
            return str(upstream.make_url("/")), headers, payload

        monkeypatch.setattr(web_search, "_request", local)

        async def post(session, body, status=200, **headers):
            headers.setdefault("Authorization", f"Bearer {session.token}")
            async with client.post(
                gateway.base_url + web_search.PATH, headers=headers, json=body
            ) as response:
                assert response.status == status
                if status == 200:
                    data = await response.json()
                    assert data["id"] == 42 and data["jsonrpc"] == "2.0"
                    assert KEY not in str(data) and session.token not in str(data)
                    return data

        try:
            yield gateway, post, trace, calls, replies, endpoints
        finally:
            await gateway.stop()


def agent(**kwargs):
    return GatewaySession(episode_id="ep", model="unused", **kwargs)


@pytest.mark.parametrize("provider", ["serper", "tavily"])
async def test_mcp_discovery_search_and_fetch(gateway, provider):
    server, post, trace, calls, replies, endpoints = gateway
    session = server.open_session(
        agent(web_search=WebSearch(provider=provider, max_calls=2)), trace
    )
    init = await post(session, message("initialize", {"protocolVersion": "2025-06-18"}))
    assert init["result"]["protocolVersion"] == "2025-06-18"
    for method in ("notifications/initialized", "tools/call"):
        await post(session, {"jsonrpc": "2.0", "method": method, "params": SEARCH}, 202)
    assert (await post(session, message("ping")))["result"] == {}
    tools = (await post(session, message("tools/list")))["result"]["tools"]
    assert [tool["name"] for tool in tools] == ["web_search", "web_fetch"]
    assert not calls
    if provider == "serper":
        search = {"organic": [{"link": URL, "title": "Example", "snippet": "article"}]}
        page = {"markdown": "# Article", "text": "fallback"}
        header, value = "X-API-KEY", KEY
        payloads = [{"q": "find an article", "num": 5}, {"url": URL, "includeMarkdown": True}]
        urls = ["https://google.serper.dev/search", "https://scrape.serper.dev"]
    else:
        search = {"results": [{"url": URL, "title": "Example", "content": "article"}]}
        page = {"results": [{"raw_content": "# Article"}]}
        header, value = "Authorization", f"Bearer {KEY}"
        payloads = [{"query": "find an article", "max_results": 5}, {"urls": [URL]}]
        urls = ["https://api.tavily.com/search", "https://api.tavily.com/extract"]
    replies.extend([web.json_response(search), web.json_response(page)])
    rows = (await post(session, message()))["result"]["content"][0]["text"]
    assert json.loads(rows) == [{"title": "Example", "url": URL, "snippet": "article"}]
    page = await post(session, message(params=FETCH))
    assert page["result"]["content"][0]["text"] == "# Article"
    assert endpoints == urls
    assert [data for _, data in calls] == payloads
    for headers, _ in calls:
        assert headers[header] == value and session.token not in str(headers)
    assert session.web_calls == 2
    moved = server.open_session(agent(web_search=session.web_search), trace)
    moved.restore(session.accounting())
    assert (await post(moved, message()))["result"]["isError"]
    assert len(calls) == 2
    text = trace.path.read_text()
    assert not any(s in text for s in (KEY, session.token, URL, "find an article", "Article"))
    events = [TypeAdapter(TransportEvent).validate_json(line) for line in text.splitlines()]
    assert [e.disposition for e in events] == ["forwarded", "forwarded", "refused"]
    assert events[0].response_digest and events[0].provider == provider


async def test_only_a_live_enabled_agent_token_can_spend(gateway):
    server, post, trace, calls, *_ = gateway
    await post(server.open_session(agent()), message(), 403)
    for purpose, status in (("judge", 403), ("egress", 401)):
        session = server.open_session(agent(purpose=purpose, web_search=WebSearch()))
        await post(session, message(), status)
    session = server.open_session(agent(web_search=WebSearch()), trace)
    await post(session, message(), 403, Origin="https://example.org")
    await post(session, message(), 401, Authorization="Bearer unknown")
    await post(session, message(), 400, **{"MCP-Protocol-Version": "unknown"})
    await post(session, message(params={"q": "x" * 65536}), 413)
    await post(session, [{"jsonrpc": "2.0"}], 400)
    session.suspended = True
    await post(session, message(), 403)
    server.close_session(session)
    await post(session, message(), 401)
    assert not calls and not trace.path.read_text()


async def test_invalid_arguments_cannot_select_upstreams_or_spend(gateway):
    server, post, _, calls, *_ = gateway
    session = server.open_session(agent(web_search=WebSearch()))
    for url in (
        "file:///etc/passwd",
        "http://localhost",
        "http://127.0.0.1",
        "http://[::1]",
        "https://user@example.org",
        "https://example.org:port",
    ):
        result = await post(
            session, message(params={"name": "web_fetch", "arguments": {"url": url}})
        )
        assert result["result"]["isError"]
    for args in ({"query": "x", "key": "mine"}, {"query": ""}, {"query": "x" * 4097}, None):
        result = await post(session, message(params={"name": "web_search", "arguments": args}))
        assert result["result"]["isError"]
    assert "error" in await post(session, message(params={"name": "run"}))
    assert not calls and session.web_calls == 0


async def test_failed_calls_share_the_concurrent_limit_and_do_not_leak(gateway):
    server, post, trace, calls, replies, _ = gateway
    session = server.open_session(agent(web_search=WebSearch(max_calls=1)), trace)
    replies.append(web.Response(status=403, text=KEY))
    responses = await asyncio.gather(*(post(session, message()) for _ in range(5)))
    assert all(row["result"]["isError"] for row in responses)
    assert sum("HTTP 403" in str(row) for row in responses) == 1
    assert len(calls) == session.web_calls == 1
    assert KEY not in trace.path.read_text()


async def test_provider_response_limits_and_redaction(gateway):
    server, post, _, calls, replies, _ = gateway
    session = server.open_session(agent(web_search=WebSearch()))
    replies.extend(
        [
            web.Response(status=307, headers={"Location": "/"}),
            web.Response(text=KEY),
            web.json_response({}),
            web.json_response({"text": "x" * (4 * 1024 * 1024)}),
            web.json_response({"text": KEY + session.token + "y" * 51000}),
        ]
    )
    for _ in range(4):
        assert (await post(session, message(params=FETCH)))["result"]["isError"]
    result = (await post(session, message(params=FETCH)))["result"]
    assert not result["isError"]
    assert result["content"][0]["text"].endswith("[truncated]")
    assert len(calls) == 5
