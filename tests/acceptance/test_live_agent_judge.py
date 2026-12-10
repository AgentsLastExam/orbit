from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

import pytest

from orbit.core.config import AgentJudgeConfig, RunConfig, VerificationConfig
from orbit.core.harness import EffectiveAgentResources
from orbit.core.lock import TaskSource
from orbit.core.verdict import Status
from orbit.run.episode import run_episode
from orbit.run.gateway.server import Gateway
from orbit.run.harnesses.builtin import OracleHarness
from orbit.run.protocol.episode_protocol import EpisodeProtocol
from orbit.run.provenance import ProvenanceInputs, agent_provenance, gateway_provenance
from orbit.run.providers.docker import DockerProvider
from orbit.run.scaffold import scaffold_task
from orbit.run.secrets import provider_endpoint
from orbit.run.tasksets.manifest import load_tasks
from orbit_verify import _agents
from tests.support import edit_task_config, provider_registry

from .trajectory import MODELS

pytestmark = [pytest.mark.needs_docker, pytest.mark.needs_llm]

CASES = (
    ("codex-cli", "ORBIT_LIVE_CODEX_CLI_VERSION", "openai"),
    ("claude-code", "ORBIT_LIVE_CLAUDE_CODE_VERSION", "anthropic"),
)


@pytest.mark.parametrize(
    ("adapter", "version_env", "provider"),
    CASES,
    ids=[case[0] for case in CASES],
)
@pytest.mark.parametrize("authentication", ["api-key", "subscription"])
@pytest.mark.asyncio
async def test_live_agent_judge_records_transcript_without_an_extra_trajectory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authentication: Literal["api-key", "subscription"],
    adapter: str,
    version_env: str,
    provider: str,
) -> None:
    key_env, _ = provider_endpoint(provider)
    if authentication == "subscription":
        if os.environ.get("ORBIT_LIVE_SUBSCRIPTION_JUDGE") != "1":
            pytest.skip("set ORBIT_LIVE_SUBSCRIPTION_JUDGE=1 to spend a Judge subscription")
        monkeypatch.delenv(key_env, raising=False)
    elif not os.environ.get(key_env):
        pytest.skip(f"no {key_env}")
    version = os.environ.get(version_env)
    if not version:
        pytest.skip(f"no exact Agent Judge CLI version in {version_env}")
    task_path = scaffold_task(tmp_path / "verification-agent-judge")
    edit_task_config(task_path, {"verifier": {"network_mode": "no-network", "timeout_sec": 300}})
    (task_path / "tests" / "verify.py").write_text(
        "from orbit_verify import judge, write\n"
        'result = judge("agent", prompt="Read result.txt. Choose yes if it says hello, else no.", '
        'files=["/home/user/output/result.txt"], output_schema={"type": "object", '
        '"properties": {"choice": {"enum": ["yes", "no"]}}, "required": ["choice"]})\n'
        'write({"reward": float(result["choice"] == "yes")})\n'
    )
    task = load_tasks(task_path)[0]
    verification = VerificationConfig(
        agent=AgentJudgeConfig(
            provider=provider,  # type: ignore[arg-type]
            adapter=adapter,  # type: ignore[arg-type]
            version=version,
            authentication=authentication,
            model=MODELS[provider],
            reasoning_effort="high",
        )
    )
    settings = RunConfig(verification=verification)
    harness = OracleHarness()
    # A verifier reaches its Judge only through a Gateway session, which holds the key.
    gateway = Gateway()
    gateway_url = await gateway.start()
    try:
        result = await run_episode(
            task,
            EpisodeProtocol(harness),
            provider_registry(DockerProvider()),
            gateway=gateway,
            gateway_url=gateway_url,
            run_dir=tmp_path,
            provenance=ProvenanceInputs(
                source=TaskSource(kind="local", path=str(task_path)),
                agent=agent_provenance(harness, "", settings, EffectiveAgentResources()),
                gateway=gateway_provenance(settings),
                config_hash=settings.config_hash,
            ),
            verification_config=verification,
        )
    finally:
        await gateway.stop()
    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    assert result.verdict.rewards == {"reward": 1.0}
    record = json.loads((result.run_dir / "verification.json").read_text())
    assert "agent_trajectory" not in record
    assert (
        next(
            json.loads(line)["invocation"]["adapter"]
            for line in (result.run_dir / "agent-judge.jsonl").read_text().splitlines()
            if json.loads(line)["event"] == "completed"
        )
        == adapter
    )
    agent_log = result.run_dir / "agent-judge.jsonl"
    assert agent_log.is_file()
    transcript = [
        event["stdout"]
        for line in agent_log.read_text().splitlines()
        if (event := json.loads(line))["event"] == "response"
    ][-1]
    _, final = _agents._final_response(adapter, transcript)
    assert final is not None
    assert json.loads(final)["choice"] == "yes"
    assert result.lock is not None
    assert len(result.lock.judges) == 1
    assert result.lock.judges[0].kind == "agent"
    assert result.lock.judges[0].authentication == authentication
    assert result.lock.judges[0].adapter == adapter
    assert result.lock.judges[0].adapter_version
    assert result.lock.judges[0].reasoning_effort == "high"
    assert not (result.run_dir / "logs" / adapter).exists()
    if secret := os.environ.get(key_env):
        for path in result.run_dir.rglob("*"):
            if path.is_file() and secret.encode() in path.read_bytes():
                pytest.fail(f"provider credential in {path.name}")
