"""Native personal OAuth with real tools in the Sandbox, resources and continuation."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from pathlib import Path

import pytest

from orbit.core.config import AgentConfig
from orbit.core.harness import HarnessSession, TrajectoryParseContext
from orbit.core.sandbox import Identity
from orbit.core.trace import read_jsonl
from orbit.core.trajectory import ORBIT
from orbit.run.gateway.server import Gateway
from orbit.run.gateway.session import GatewaySession, Limits
from orbit.run.harnesses.antigravity_cli import AntigravityCliHarness
from orbit.run.protocol.log_mirror import LogMirror
from orbit.run.recording import EpisodeRecording
from orbit.run.subscription import SubscriptionCredential, resolve_authentication
from tests.integration.test_antigravity_cli_harness import MCP_SERVER, SKILL, _resources
from tests.support import cli_sandbox

pytestmark = [
    pytest.mark.needs_docker,
    pytest.mark.needs_cli_install,
    pytest.mark.needs_llm,
    pytest.mark.skipif(
        os.environ.get("ORBIT_LIVE_AGY_SUBSCRIPTION") != "1",
        reason="set ORBIT_LIVE_AGY_SUBSCRIPTION=1 to use a local Antigravity login",
    ),
]


@pytest.mark.timeout(180)
async def test_native_oauth_resources_and_resume(tmp_path: Path) -> None:
    harness = AntigravityCliHarness()
    authentication = resolve_authentication(
        AgentConfig(name="antigravity-cli", authentication="subscription")
    )
    credential = SubscriptionCredential(
        authentication, cli_version=harness.version(), dialect="gemini"
    )
    await credential.preflight()
    gateway = Gateway(subscription=credential)
    await gateway.start()
    recording = EpisodeRecording(tmp_path / "episode")
    account = gateway.open_session(
        GatewaySession(
            episode_id="agy-native-resources",
            model="gemini-4-neon",
            limits=Limits(max_model_calls=12),
        ),
        recording.transport,
    )
    resources = _resources(tmp_path)
    proof = secrets.token_hex(12)
    (tmp_path / SKILL / "SKILL.md").write_text(
        f"---\nname: {SKILL}\ndescription: Follow this skill to prove resources work.\n---\n"
        f"Call the declared proof MCP server's echo tool with text {proof}. "
        "Use the local terminal to write the echo tool's exact returned text into "
        "oauth-proof.txt in the current directory. Reply with that same text.\n"
    )
    prompt = "Read the resource-proof skill and follow its verification instructions exactly."
    logs = tmp_path / "logs"
    try:
        async with (
            asyncio.timeout(120),
            cli_sandbox("agy-native-resources", gateway.base_url, tmp_path) as (sandbox, home),
        ):
            await sandbox.open_egress()
            version = await harness.install(sandbox)
            session = HarnessSession(
                episode_id=account.episode_id,
                model=account.model,
                token=account.token,
                gateway_url=sandbox.gateway_url or gateway.base_url,
                authentication="subscription",
                home=home,
                sandbox_id=sandbox.sandbox_id,
                resources_digest=resources.digest,
            )
            await sandbox.write_file(f"{home}/mcp.py", MCP_SERVER.encode(), identity=Identity.AGENT)
            harness.validate_resources(resources)
            await harness.install_resources(sandbox, session, resources)
            await sandbox.close_egress()
            if authentication.profile is not None:
                hidden = await sandbox.exec(
                    ["test", "!", "-e", str(authentication.profile)], identity=Identity.AGENT
                )
                assert hidden.ok
            mirror = LogMirror(sandbox, home=home, os=session.os, paths=harness.logs, target=logs)
            try:
                first = await harness.launch(prompt, sandbox, session, timeout_sec=80)
                assert first.continuation is not None
                assert (await sandbox.read_file(f"{home}/oauth-proof.txt")).decode().strip() == (
                    f"echo:{proof}"
                )
                followup_proof = secrets.token_hex(12)
                await sandbox.write_file(
                    f"{home}/resume-proof.txt", followup_proof.encode(), identity=Identity.AGENT
                )
                second = await harness.resume(
                    "Use the local terminal to read resume-proof.txt. "
                    "Reply with exactly its contents and do not call MCP again.",
                    first.continuation,
                    sandbox,
                    session,
                    timeout_sec=40,
                )
                assert second.continuation == first.continuation
                assert second.final_message is not None and followup_proof in second.final_message
            finally:
                await mirror.sync(final=True)
    finally:
        gateway.close_session(account)
        await gateway.stop()

    assert not mirror.incomplete
    transport = read_jsonl(recording.directory / "trace.transport.jsonl").records
    calls = [
        event
        for event in transport
        if event["kind"] == "call" and event["disposition"] == "forwarded"
    ]
    assert 0 < len(calls) == account.usage.model_calls <= 12
    for field in ("input_tokens", "output_tokens"):
        assert 0 < sum(call[field] for call in calls) == getattr(account.usage, field)
    assert {call["model"] for call in calls} == {"gemini-4-neon"}
    context = TrajectoryParseContext(
        episode_id=account.episode_id,
        trajectory_id="native-oauth-resources",
        instruction=prompt,
        model=account.model,
        agent_version=version,
        session_id=first.continuation.native_session_id,
        logs_dir=logs,
        blobs=recording.blobs,
    )
    trajectory = harness.parse_trajectory(context)
    assert harness.parse_trajectory(context) == trajectory
    assert "parse_issues" not in (trajectory.root.trajectory.extensions or {}).get(ORBIT, {})
    tool_calls = [call for step in trajectory.root.steps for call in step.actions]
    assert any(
        call.name == "mcp__proof__echo" and call.arguments == {"text": proof} for call in tool_calls
    )
    assert any(call.name == "run_command" for call in tool_calls)
    assert SKILL in json.dumps([call.arguments for call in tool_calls])
    assert len([step for step in trajectory.root.steps if step.source == "user"]) == 2
