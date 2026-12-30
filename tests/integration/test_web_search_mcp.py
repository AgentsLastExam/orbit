"""Real CLI episodes calling both tools through the Gateway, with local upstreams."""

from __future__ import annotations

import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from orbit.core.lock import RunLock
from orbit.run.cli.tasks import _config, _run_one
from orbit.run.gateway import web_search
from tests.integration.scripted_model import ScriptedModel
from tests.support import CONTAINER_BASE, docker_leaf, write_task

pytestmark = [pytest.mark.integration, pytest.mark.needs_cli_install, pytest.mark.needs_docker]


@pytest.mark.parametrize(
    ("harness", "model_name"), [("codex-cli", "gpt-5-mini"), ("claude-code", "claude-sonnet-4-5")]
)
async def test_cli_searches_and_reads_through_the_episode_gateway(
    tmp_path, monkeypatch, harness, model_name
):
    docker_leaf()
    task = write_task(
        tmp_path / "task",
        dockerfile=None,
        config={
            "environment": {"image": CONTAINER_BASE, "memory_mb": 2048, "storage_mb": 2048},
            "agent": {"network_mode": "public"},
        },
        test="#!/bin/sh\necho '{\"reward\":1}' > /logs/verifier/reward.json\n",
    )
    url = "https://www.example.org/article"
    query = {"query": "example article"}
    if harness == "claude-code":
        search = "mcp__web-search__web_search"
        fetch = "mcp__web-search__web_fetch"
        script = (
            ("ToolSearch", {"query": f"select:{search},{fetch}"}),
            (search, query),
            (fetch, {"url": url}),
        )
    else:
        script = (
            ("mcp__web_search.web_search", query),
            ("mcp__web_search.web_fetch", {"url": url}),
        )
    model = ScriptedModel(script=script)
    upstream = await model.start()
    monkeypatch.setenv("ORBIT_TEST_MODEL_KEY", "test-only-model")
    monkeypatch.setenv("ORBIT_TAVILY_API_KEY", "test-only-search")
    config = tmp_path / "run.toml"
    config.write_text(f"""
[sandbox]
providers = ["docker:runc"]
[agent]
name = "{harness}"
authentication = "api-key"
model = "{model_name}"
mcp_servers = [{{builtin = "web-search", provider = "tavily", max_calls = 2}}]
[gateway]
base_url = "{upstream}"
api_key_env = "ORBIT_TEST_MODEL_KEY"
""")

    async def answer(request):
        assert request.headers["Authorization"] == "Bearer test-only-search"
        payload = await request.json()
        if "query" in payload:
            return web.json_response({"results": [{"url": url, "title": "Test search hit"}]})
        assert payload["urls"] == [url]
        return web.json_response({"results": [{"raw_content": "Test article body"}]})

    app = web.Application()
    app.router.add_post("/", answer)
    original = web_search._request
    try:
        async with TestServer(app) as service:

            def local(*args):
                _, headers, payload = original(*args)
                return str(service.make_url("/")), headers, payload

            monkeypatch.setattr(web_search, "_request", local)
            settings = _config(config, None, agent=None, model=None)
            runs = tmp_path / "runs"
            assert await _run_one(str(task), settings, runs) == 0
    finally:
        await model.stop()
    conversation = json.dumps(model.requests)
    assert "Test search hit" in conversation and "Test article body" in conversation
    assert "test-only-search" not in conversation
    (lock_path,) = runs.rglob("lock.json")
    lock = RunLock.model_validate_json(lock_path.read_text())
    assert not lock.agent.provider_web_tools
    assert lock.agent.resources[0].web_search.max_calls == 2
    assert "test-only-search" not in lock_path.read_text()
    events = map(json.loads, lock_path.with_name("trace.transport.jsonl").read_text().splitlines())
    assert [e["tool"] for e in events if e["kind"] == "web_tool"] == ["web_search", "web_fetch"]
