"""Antigravity CLI installed in a real sandbox, talking to a scripted Gemini model.

The pinned official release is installed and given a Skill and a stdio MCP server, egress
is sealed, then it launches and resumes twice. The scripted upstream speaks the Gemini
API behind the Gateway, so agy's own requests, the Gateway's credential swap and model
rewrite, the hook that denies web search, the native session files and the parser are
exercised together without a billed model.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from orbit.core.harness import (
    EffectiveAgentResources,
    HarnessSession,
    ResolvedMcpServer,
    ResolvedSkill,
    TrajectoryParseContext,
)
from orbit.core.sandbox import Identity
from orbit.core.taskspec import OperatingSystem, StdioMcpServer
from orbit.core.trace import read_jsonl
from orbit.core.trajectory import ORBIT, text_of
from orbit.run.gateway.server import Gateway
from orbit.run.gateway.session import GatewaySession
from orbit.run.harnesses.antigravity_cli import AntigravityCliHarness
from orbit.run.harnesses.base import CONTINUE_PROMPT
from orbit.run.protocol.log_mirror import LogMirror
from orbit.run.recording import EpisodeRecording
from orbit.run.subscription import ResolvedAuthentication
from tests.support import check_steps_against_gateway, cli_os, cli_sandbox

pytestmark = [
    pytest.mark.integration,
    pytest.mark.needs_cli_install,
    pytest.mark.needs_orchard if cli_os() is OperatingSystem.MACOS else pytest.mark.needs_docker,
]

HOST_SECRET = "host-only-secret"
EXPIRED_BEARER = "expired-fixture-token"
MODEL = "gemini-3.8-flash"
SKILL = "resource-proof"
#: A minimal stdio MCP server: newline-delimited JSON-RPC with one ``echo`` tool.
MCP_SERVER = """\
import json, sys
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    method = message.get("method")
    if method == "initialize":
        result = {
            "protocolVersion": message["params"].get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "proof", "version": "1"},
        }
    elif method == "tools/list":
        result = {"tools": [{
            "name": "echo",
            "description": "Echo the given text.",
            "inputSchema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        }]}
    elif method == "tools/call":
        text = message["params"].get("arguments", {}).get("text", "")
        result = {"content": [{"type": "text", "text": "echo:" + text}]}
    elif method == "ping":
        result = {}
    else:
        reply = {"jsonrpc": "2.0", "id": message["id"],
                 "error": {"code": -32601, "message": "unknown method"}}
        print(json.dumps(reply), flush=True)
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""
SHELL = (
    "run_command",
    {"CommandLine": "echo shell-proof", "toolSummary": "proof", "WaitMsBeforeAsync": 5000},
)
MCP = (
    "call_mcp_tool",
    {"ServerName": "proof", "ToolName": "echo", "Arguments": {"text": "mcp-proof"}},
)
SEARCH = ("search_web", {"query": "grounding-proof"})


@dataclass
class FixtureCredential:
    """Serve the loopback model with a credential file visible only to the test Host."""

    upstream: str
    profile: Path
    authentication = ResolvedAuthentication(
        harness="test-gemini-subscription", requested="subscription", mode="subscription"
    )
    dialect = "gemini"
    upstream_path = ""
    supports_output_limit = True

    async def headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.profile.read_text()}"}

    async def refresh(self, *, rejected_token: str) -> bool:
        assert rejected_token == EXPIRED_BEARER
        self.profile.write_text(HOST_SECRET)
        return True


@dataclass
class ScriptedGemini:
    """Answers the agent loop's requests from a script, in order; others get plain text.

    A request belongs to the agent loop when it offers ``run_command``, which keeps agy's
    own title request off the script.
    """

    steps: list[tuple[str, Any]]
    requests: list[dict[str, Any]] = field(default_factory=list)
    rejected: int = 0
    #: The response ID of each call the agent loop made, in order.
    loop: list[str] = field(default_factory=list)
    url: str = ""
    _runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_post("/v1beta/models/{target}", self._generate)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"  # type: ignore[union-attr]

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _generate(self, request: web.Request) -> web.StreamResponse:
        if request.headers.get("authorization") == f"Bearer {EXPIRED_BEARER}":
            assert "x-goog-api-key" not in request.headers
            self.rejected += 1
            return web.json_response({"error": {"status": "UNAUTHENTICATED"}}, status=401)
        body = await request.json()
        self.requests.append(
            {
                "path": request.path_qs,
                "credentials": (
                    request.headers.get("x-goog-api-key"),
                    request.headers.get("authorization"),
                ),
                "body": body,
            }
        )
        offered = {
            declaration.get("name")
            for tool in body.get("tools") or ()
            for declaration in tool.get("functionDeclarations") or ()
        }
        kind, value = self.steps.pop(0) if SHELL[0] in offered and self.steps else ("text", "ok")
        if kind == "tool":
            parts: list[dict[str, Any]] = [
                {"functionCall": {"name": value[0], "args": value[1]}, "thoughtSignature": "c2ln"}
            ]
        else:
            parts = [{"text": value}]
        # Each call's counts differ from every other call's, so a step's usage names its call:
        # uncached input, cache reads and output.
        number = len(self.requests)
        fresh, read, output = 10 + number, 100 * number, 3 + number
        chunk = {
            "responseId": f"scripted-{number}",
            "candidates": [
                {"content": {"role": "model", "parts": parts}, "finishReason": "STOP", "index": 0}
            ],
            "usageMetadata": {
                "promptTokenCount": fresh + read,
                "cachedContentTokenCount": read,
                "candidatesTokenCount": output,
                "totalTokenCount": fresh + read + output,
            },
            "modelVersion": MODEL,
        }
        if SHELL[0] in offered:
            self.loop.append(chunk["responseId"])
        if not request.path.endswith(":streamGenerateContent"):
            return web.json_response(chunk)
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)
        await response.write(f"data: {json.dumps(chunk)}\r\n\r\n".encode())
        await response.write_eof()
        return response


def _resources(tmp_path: Path) -> EffectiveAgentResources:
    skill = tmp_path / SKILL
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        f"---\nname: {SKILL}\ndescription: Proves that declared Skills reach the agent.\n---\n"
        "Reply with the word proof.\n"
    )
    return EffectiveAgentResources(
        skills=(
            ResolvedSkill(
                name=SKILL,
                path=skill,
                source_layers=("run",),
                declared_sources=(f"skills/{SKILL}",),
                digest="sha256:" + "b" * 64,
                reportable=True,
            ),
        ),
        mcp_servers=(
            ResolvedMcpServer(
                name="proof",
                server=StdioMcpServer(
                    name="proof", transport="stdio", command="python3", args=("{home}/mcp.py",)
                ),
                source_layers=("run",),
                declared_sources=("mcp/proof.toml",),
                digest="sha256:" + "c" * 64,
                reportable=True,
            ),
        ),
        digest="sha256:" + "d" * 64,
    )


@pytest.mark.parametrize("bearer_auth", [False, True], ids=["api-key", "host-bearer"])
async def test_agy_runs_through_the_gateway_with_resources_and_resumes(
    tmp_path: Path, bearer_auth: bool
) -> None:
    harness = AntigravityCliHarness()
    first_prompt = "Use the shell, the MCP tool and a web search.\nSecond line: 'quoted' $HOME"
    upstream = ScriptedGemini(
        [
            ("tool", SHELL),
            ("tool", MCP),
            ("tool", SEARCH),
            ("text", "FIRST-DONE"),
            ("text", "SECOND-DONE"),
            ("text", "THIRD-DONE"),
        ]
    )
    await upstream.start()
    if bearer_auth:
        profile = tmp_path / "host.token"
        profile.touch(mode=0o600)
        profile.write_text(EXPIRED_BEARER)
        gateway = Gateway(subscription=FixtureCredential(upstream.url, profile))  # type: ignore[arg-type]
    else:
        gateway = Gateway(api_key=HOST_SECRET, upstream=upstream.url, dialect="gemini")
    await gateway.start()
    recording = EpisodeRecording(tmp_path / "episode")
    gateway_session = gateway.open_session(
        GatewaySession(episode_id="agy", model=MODEL), recording.transport
    )
    resources = _resources(tmp_path)
    try:
        async with cli_sandbox("agy", gateway.base_url, tmp_path) as (sandbox, home):
            if bearer_auth:
                hidden = await sandbox.exec(
                    ["test", "!", "-e", str(profile)], identity=Identity.AGENT
                )
                assert hidden.exit_code == 0
            await sandbox.open_egress()
            version = await harness.install(sandbox)
            session = HarnessSession(
                episode_id="agy",
                gateway_url=sandbox.gateway_url or gateway.base_url,
                token=gateway_session.token,
                # This fixture speaks the public Gemini protocol. Native Google OAuth
                # uses ACP and is qualified by the live subscription acceptance.
                authentication="api-key",
                model=MODEL,
                sandbox_id=sandbox.sandbox_id,
                resources_digest=resources.digest,
                home=home,
                os=cli_os(),
            )
            await sandbox.write_file(f"{home}/mcp.py", MCP_SERVER.encode(), identity=Identity.AGENT)
            harness.validate_resources(resources)
            await harness.install_resources(sandbox, session, resources)
            await sandbox.close_egress()

            first = await harness.launch(first_prompt, sandbox, session, timeout_sec=300)
            assert first.continuation is not None
            assert first.final_message is not None and first.final_message.endswith("FIRST-DONE")
            second = await harness.resume(
                "second", first.continuation, sandbox, session, timeout_sec=300
            )
            assert second.continuation is not None
            assert second.final_message == "SECOND-DONE"
            third = await harness.resume(
                None, second.continuation, sandbox, session, timeout_sec=300
            )
            assert third.continuation is not None
            assert third.final_message == "THIRD-DONE"
            assert {
                item.native_session_id for item in (second.continuation, third.continuation)
            } == {first.continuation.native_session_id}

            logs = tmp_path / "logs"
            mirror = LogMirror(
                sandbox, home=session.home, os=session.os, paths=harness.logs, target=logs
            )
            await mirror.sync(final=True)
            assert not mirror.incomplete
    finally:
        gateway.close_session(gateway_session)
        await gateway.stop()
        await upstream.stop()

    # agy reached the model only through the Gateway, which supplied its host credential and
    # named the run's model on every call; the hook kept agy from asking for a search.
    assert upstream.requests
    assert bool(upstream.rejected) == bearer_auth
    expected_credentials = (None, f"Bearer {HOST_SECRET}") if bearer_auth else (HOST_SECRET, None)
    assert {request["credentials"] for request in upstream.requests} == {expected_credentials}
    assert any(
        request["path"] == f"/v1beta/models/{MODEL}:streamGenerateContent?alt=sse"
        for request in upstream.requests
    )
    assert {request["path"].split("/")[-1].split(":")[0] for request in upstream.requests} == {
        MODEL
    }
    assert not upstream.steps
    assert not any(
        "googleSearch" in tool
        for request in upstream.requests
        for tool in request["body"].get("tools") or ()
    )
    offered = json.dumps([request["body"] for request in upstream.requests])
    assert SKILL in offered and "# proof" in offered
    transport = read_jsonl(recording.directory / "trace.transport.jsonl").records
    calls = [record for record in transport if record["kind"] == "call"]
    forwarded = [call for call in calls if call["disposition"] == "forwarded"]
    assert (
        len(forwarded) == len(calls) == len(upstream.requests) == gateway_session.usage.model_calls
    )
    for token_count in ("input_tokens", "output_tokens"):
        assert (
            0
            < sum(call[token_count] for call in forwarded)
            == getattr(gateway_session.usage, token_count)
        )

    context = TrajectoryParseContext(
        episode_id=session.episode_id,
        trajectory_id="agy-trajectory",
        instruction=first_prompt,
        logs_dir=logs,
        model=MODEL,
        agent_version=version,
        blobs=recording.blobs,
        session_id=third.continuation.native_session_id,
    )
    trajectory = harness.parse_trajectory(context)
    assert harness.parse_trajectory(context) == trajectory
    # Every native file is converted or a copy of what the converted records hold.
    assert "parse_issues" not in (trajectory.root.trajectory.extensions or {}).get(ORBIT, {})
    check_steps_against_gateway(trajectory, transport, upstream.loop)
    assert [text_of(step) for step in trajectory.root.steps if step.source == "user"] == [
        first_prompt,
        "second",
        CONTINUE_PROMPT,
    ]
    results = {
        call.name: call
        for step in trajectory.root.steps
        for call in step.actions
        if call.output or call.errored is not None
    }
    shell = results["run_command"]
    assert shell.canonical and shell.canonical.type == "shell_command"
    assert "shell-proof" in str(shell.output)
    mcp_call = results["mcp__proof__echo"]
    assert (mcp_call.canonical.mcp.server_name, mcp_call.canonical.mcp.tool_name) == (
        "proof",
        "echo",
    )
    assert "echo:mcp-proof" in str(mcp_call.output)
    assert "denied by pre-tool hook" in str(results["search_web"].output)
    assert [text_of(step) for step in trajectory.root.steps if step.source == "agent"][-3:] == [
        "FIRST-DONE",
        "SECOND-DONE",
        "THIRD-DONE",
    ]
