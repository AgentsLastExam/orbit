"""Judges reach their own endpoint through the Gateway, with a key the sandbox never sees."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from aiohttp import ClientSession, web
from tests.support import oracle_config, write_task
from tests.unit.test_subscription_auth import codex_profile

from orbit.core.config import AgentJudgeConfig, VerificationConfig
from orbit.core.errors import SubscriptionAuthenticationError, SubscriptionEntitlementError
from orbit.core.trace import read_jsonl
from orbit.run import subscription
from orbit.run.execution import _services
from orbit.run.gateway.server import REQUEST_PATHS, Gateway
from orbit.run.gateway.session import GatewaySession
from orbit.run.harnesses.claude_code import ClaudeCodeHarness
from orbit.run.harnesses.codex_cli import CodexCliHarness
from orbit.run.recording import EpisodeRecording
from orbit.run.tasksets.manifest import load_tasks
from orbit.run.verification import (
    judge_endpoints,
    open_judge_sessions,
    preflight_judges,
    resolve_judge_subscription,
    verifier_judge_config,
)

pytestmark = pytest.mark.unit

JUDGE_KEY = "sk-judge-real-credential"


@pytest.mark.asyncio
async def test_a_judge_session_reaches_its_own_endpoint_and_never_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, str]] = []

    async def responses(request: web.Request) -> web.Response:
        payload = await request.json()
        seen.append((request.headers.get("authorization", ""), payload["model"]))
        return web.json_response(
            {
                "id": f"resp-{len(seen)}",
                "status": "completed",
                "output_text": '{"choice":"yes","reasoning":"ok"}',
                "usage": {"input_tokens": 3, "output_tokens": 2},
            }
        )

    app = web.Application()
    app.router.add_post("/judge/v1/responses", responses)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    upstream = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/judge"

    monkeypatch.setenv("ORBIT_OPENAI_API_KEY", JUDGE_KEY)
    monkeypatch.setenv("ORBIT_OPENAI_BASE_URL", upstream)
    config = VerificationConfig.model_validate(
        {
            "llm": {
                "provider": "openai",
                "dialect": "openai-responses",
                "model": "judge-model",
                "reasoning_effort": "medium",
            }
        }
    )
    assert judge_endpoints(config) == {"llm": f"{upstream}/v1/responses"}
    gateway = Gateway(host="127.0.0.1")
    url = await gateway.start()
    recording = EpisodeRecording(tmp_path)
    try:
        sessions = open_judge_sessions(gateway, config, episode_id="e1", trace=recording.transport)
        token = sessions["llm"].token
        payload, env = verifier_judge_config(config, {"llm": token}, url)
        assert payload["llm"] == {
            "model": "judge-model",
            "reasoning_effort": "medium",
            "base_url": f"{url}/v1/responses",
            "api_key_env": "ORBIT_LLM_JUDGE_TOKEN",
        }
        assert env == {"ORBIT_LLM_JUDGE_TOKEN": token}
        assert JUDGE_KEY not in json.dumps(payload)

        # With the provider's web search, as a Codex Agent Judge offers it: nothing a
        # Judge asks for is refused, whatever the Task's network.
        body = {"model": "anything", "input": "judge this", "tools": [{"type": "web_search"}]}
        async with ClientSession() as client:
            for _ in range(2):
                async with client.post(
                    f"{url}/v1/responses",
                    json=body,
                    headers={"authorization": f"Bearer {token}"},
                ) as response:
                    assert response.status == 200
            async with client.post(
                f"{url}/v1/messages", json=body, headers={"x-api-key": token}
            ) as wrong:
                assert wrong.status == 404
    finally:
        for opened in sessions.values():
            gateway.close_session(opened)
        await gateway.stop()
        await runner.cleanup()

    # Two identical requests both reached the Judge: a retried verdict samples again.
    assert seen == [(f"Bearer {JUDGE_KEY}", "judge-model")] * 2
    calls = [
        r for r in read_jsonl(tmp_path / "trace.transport.jsonl").records if r["kind"] == "call"
    ]
    assert [call["purpose"] for call in calls] == ["judge", "judge"]


def test_deepseek_judges_use_the_endpoint_for_their_dialect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ORBIT_DEEPSEEK_BASE_URL", raising=False)
    config = VerificationConfig.model_validate(
        {
            "llm": {
                "provider": "deepseek",
                "dialect": "anthropic",
                "model": "deepseek-v4-pro",
                "reasoning_effort": "high",
            },
            "agent": {
                "provider": "deepseek",
                "adapter": "claude-code",
                "version": "2.0.0",
                "model": "deepseek-v4-pro",
                "reasoning_effort": "high",
            },
        }
    )
    assert judge_endpoints(config) == {
        "llm": "https://api.deepseek.com/anthropic/v1/messages",
        "agent": "https://api.deepseek.com/anthropic",
    }


def test_a_judge_without_its_key_gets_no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORBIT_ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ORBIT_ANTHROPIC_BASE_URL", raising=False)
    config = VerificationConfig.model_validate(
        {
            "agent": {
                "provider": "anthropic",
                "adapter": "claude-code",
                "version": "2.0.0",
                "model": "claude-x",
                "reasoning_effort": "high",
            }
        }
    )
    assert judge_endpoints(config) == {"agent": "https://api.anthropic.com"}
    assert open_judge_sessions(Gateway(), config, episode_id="e", trace=None) == {}  # type: ignore[arg-type]
    payload, env = verifier_judge_config(config, {"agent": "tok"}, "http://gw:1")
    assert payload["agent"]["base_url"] == "http://gw:1"
    assert env == {"ORBIT_AGENT_JUDGE_TOKEN": "tok"}
    assert GatewaySession(episode_id="e", model="m").purpose == "agent"


@pytest.mark.asyncio
async def test_a_subscription_judge_gets_its_session_whatever_the_verifier_scan_shows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No Judge call is visible to the scan, as with getattr(orbit_verify, "judge").
    monkeypatch.setenv("ORBIT_CLAUDE_CODE_OAUTH_TOKEN", "host-login")
    config = VerificationConfig.model_validate(
        {
            "agent": {
                "provider": "anthropic",
                "adapter": "claude-code",
                "version": "2.0.0",
                "model": "claude-x",
                "reasoning_effort": "high",
                "authentication": "subscription",
            }
        }
    )
    gateway = Gateway()
    assert open_judge_sessions(gateway, config, episode_id="e", trace=None) == {}  # type: ignore[arg-type]
    payload, env = verifier_judge_config(config, {}, "http://gw:1")
    assert payload["agent"]["base_url"] == "https://api.anthropic.com" and env == {}
    credential = await resolve_judge_subscription(config)
    sessions = open_judge_sessions(
        gateway,
        config,
        episode_id="e",
        trace=None,  # type: ignore[arg-type]
        subscription=credential,
    )
    token = sessions["agent"].token
    payload, env = verifier_judge_config(config, {"agent": token}, "http://gw:1")
    assert payload["agent"]["base_url"] == "http://gw:1"
    assert env == {"ORBIT_AGENT_JUDGE_TOKEN": token}


@pytest.mark.asyncio
async def test_task_judges_share_only_their_own_cli_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = tmp_path / "dispatcher"
    codex_profile(auth / "codex-cli/auth.json")
    monkeypatch.setenv("ORBIT_CLAUDE_CODE_OAUTH_TOKEN", "test-login")
    root = tmp_path / "tasks"
    for name, adapter, provider in (
        ("a", "codex-cli", "openai"),
        ("b", "claude-code", "anthropic"),
        ("c", "codex-cli", "openai"),
    ):
        agent = {
            "adapter": adapter,
            "version": "1.2.3",
            "provider": provider,
            "model": name,
            "reasoning_effort": "high",
        }
        write_task(
            root / name, name=f"org/{name}", config={"verifier": {"judges": {"agent": agent}}}
        )
    write_task(root / "plain", name="org/plain")
    run = oracle_config(verification={"agent": {"authentication": "subscription"}})
    services = await _services(
        run,
        subscription.resolve_authentication(run.agent),
        None,
        load_tasks(root),
        host="127.0.0.1",
        auth_directory=auth,
    )
    try:
        logins = services.judge_subscriptions
        assert logins["org/a"].authentication.profile == auth / "codex-cli/auth.json"
        assert logins["org/b"].authentication.harness == "claude-code"
        assert logins["org/c"] is logins["org/a"]
        assert "org/plain" not in logins
    finally:
        await services.stop()


@pytest.mark.parametrize(
    ("harness", "provider"), [(CodexCliHarness, "openai"), (ClaudeCodeHarness, "anthropic")]
)
@pytest.mark.asyncio
async def test_native_subscription_only_serves_the_agent_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness, provider: str
) -> None:
    judge = AgentJudgeConfig(
        provider=provider,
        adapter=harness.name,
        version=harness.default_version,
        model="judge-model",
        reasoning_effort="high",
        authentication="subscription",
    )
    config = VerificationConfig(agent=judge)
    codex = harness is CodexCliHarness
    secret = "host-only-subscription-access"
    env_file = tmp_path / ".env"
    env_file.touch()
    monkeypatch.setenv("ORBIT_ENV_FILE", str(env_file))
    monkeypatch.setenv("ORBIT_CLAUDE_CODE_OAUTH_TOKEN", secret)
    profile = tmp_path / ".orbit" / "auth" / "codex-cli" / "auth.json"
    profile.parent.mkdir(parents=True)
    profile.write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {"access_token": secret, "account_id": "host-account"},
            }
        )
    )
    profile.chmod(0o600)
    monkeypatch.setenv(f"ORBIT_{provider.upper()}_API_KEY", "api-key-for-another-account")
    monkeypatch.setenv(f"ORBIT_{provider.upper()}_BASE_URL", "https://override.invalid")

    received = []
    status = 200
    stream_status = "completed"

    async def respond(request: web.Request) -> web.Response:
        body = await request.json()
        received.append((request.path, request.headers.copy(), body))
        if status != 200:
            return web.json_response(
                {"error": {"message": f"invalid {secret} host-account"}}, status=status
            )
        if body.get("stream"):
            return web.Response(
                text="data: "
                + json.dumps(
                    {"type": f"response.{stream_status}", "response": {"status": stream_status}}
                )
                + "\n\n",
                content_type="text/event-stream",
            )
        return web.json_response(
            {"id": "response-1", "usage": {"input_tokens": 2, "output_tokens": 1}}
        )

    app = web.Application()
    app.router.add_post("/{tail:.*}", respond)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    server = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    monkeypatch.setitem(subscription._UPSTREAMS, harness.name, server + "/judge")
    gateway = Gateway(
        api_key="solver-key", dialect=judge.dialect, upstream=server + "/solver", host="127.0.0.1"
    )
    try:
        url = await gateway.start()
        default = judge.model_dump(exclude={"authentication"})
        task = write_task(tmp_path / "task", config={"verifier": {"judges": {"agent": default}}})
        (task / "tests/verify.py").write_text(
            'from orbit_verify import judge\njudge("agent", "q")\n'
        )
        tasks = load_tasks(task)
        inherited = VerificationConfig.model_validate({"agent": {"authentication": "subscription"}})
        await preflight_judges(tasks, inherited)
        assert inherited.for_task(tasks[0].spec) == config
        if codex:
            [(path, headers, body)] = received
            assert path == "/judge/responses"
            assert body["stream"] and body["store"] is False and "instructions" not in body
            assert headers["ChatGPT-Account-ID"] == "host-account"
            assert headers["Authorization"] == f"Bearer {secret}"
            assert body["model"] == judge.model
        else:
            assert received == []  # The setup token is spent only by the native CLI.
        received.clear()
        credential = await resolve_judge_subscription(config)
        recording = EpisodeRecording(tmp_path / "episode")
        sessions = open_judge_sessions(
            gateway, config, episode_id="e", trace=recording.transport, subscription=credential
        )
        solver = gateway.open_session(GatewaySession(episode_id="e", model="solver-model"))
        token = sessions["agent"].token
        payload, env = verifier_judge_config(config, {"agent": token}, url)
        assert env == {"ORBIT_AGENT_JUDGE_TOKEN": token}
        assert payload["agent"]["base_url"] == (url + "/v1" if codex else url)
        assert payload["agent"]["api_key_env"] == "ORBIT_AGENT_JUDGE_TOKEN"
        assert secret not in json.dumps(payload) and str(profile) not in json.dumps(payload)
        assert judge_endpoints(config)["agent"] == server + "/judge"
        route = REQUEST_PATHS[judge.dialect]
        async with ClientSession() as client:
            for bearer in (solver.token, token):
                async with client.post(
                    url + route,
                    headers={
                        "Authorization": f"Bearer {bearer}",
                        "ChatGPT-Account-ID": "guest-account",
                    },
                    json={"model": "requested-by-client", "max_output_tokens": 8},
                ) as response:
                    assert response.status == 200
            status = 403
            async with client.post(
                url + route, headers={"Authorization": f"Bearer {token}"}, json={}
            ) as denied:
                assert denied.status == 403
                detail = await denied.text()
                assert secret not in detail
                if codex:
                    assert "host-account" not in detail
        (solver_path, solver_headers, solver_body), (judge_path, judge_headers, judge_body), _ = (
            received
        )
        assert solver_path == "/solver" + route
        assert solver_body["model"] == "solver-model"
        assert solver_headers.get("Authorization", solver_headers.get("x-api-key")) == (
            "Bearer solver-key" if codex else "solver-key"
        )
        assert "ChatGPT-Account-ID" not in solver_headers
        assert judge_path == ("/judge/responses" if codex else "/judge/v1/messages")
        assert (
            judge_headers["Authorization"] == f"Bearer {secret}"
            and "x-api-key" not in judge_headers
        )
        assert judge_body["model"] == judge.model
        if codex:
            assert "max_output_tokens" not in judge_body
            with pytest.raises(SubscriptionEntitlementError, match="HTTP 403"):
                await preflight_judges(tasks, config)
            status = 200
            for terminal in ("incomplete", "failed"):
                stream_status = terminal
                with pytest.raises(SubscriptionEntitlementError, match="did not serve"):
                    await preflight_judges(tasks, config)
            monkeypatch.setitem(subscription._UPSTREAMS, harness.name, "http://127.0.0.1:9")
            with pytest.raises(SubscriptionAuthenticationError, match="could not be reached"):
                await preflight_judges(tasks, config)
        calls = read_jsonl(tmp_path / "episode" / "trace.transport.jsonl").records
        assert [row["purpose"] for row in calls] == ["judge", "judge"]
        assert secret not in json.dumps(calls)
    finally:
        await gateway.stop()
        await runner.cleanup()
