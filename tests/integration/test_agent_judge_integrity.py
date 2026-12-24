from __future__ import annotations

import json
from pathlib import Path

import pytest

from orbit.core.config import AgentJudgeConfig, VerificationConfig
from orbit.core.trajectory import AtifTrajectory, TrajectoryBuilder, agent_metadata
from orbit.core.verdict import Status
from orbit.run.episode import run_episode
from orbit.run.gateway.server import Gateway
from orbit.run.harnesses.builtin import OracleHarness
from orbit.run.harnesses.claude_code import ClaudeCodeHarness
from orbit.run.harnesses.codex_cli import CodexCliHarness
from orbit.run.protocol.episode_protocol import EpisodeProtocol
from orbit.run.providers.docker import DockerProvider
from orbit.run.scaffold import scaffold_task
from orbit.run.tasksets.manifest import load_tasks
from orbit_verify import JudgeAttempt, JudgeInvocation, judge, write
from tests.support import CONTAINER_BASE, edit_task_config, provider_registry

pytestmark = pytest.mark.integration


def test_multiple_agent_judges_allow_later_checks_without_touching_solver_trajectory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    record = tmp_path / "agent-judge.jsonl"
    config = tmp_path / "config.json"
    trajectory = tmp_path / "trajectory.jsonl"
    builder = TrajectoryBuilder(
        trajectory_id="root", agent=agent_metadata(name="test", version="1")
    )
    builder.add(source="user", content="Solve it.")
    trajectory.write_bytes(builder.build().to_jsonl())
    before = trajectory.read_bytes()
    config.write_text(
        '{"agent":{"adapter":"codex-cli","version":"1.0.0","model":"m",'
        '"reasoning_effort":"high",'
        '"base_url":"https://example.test","api_key_env":"KEY"}}'
    )
    for key, value in {
        "ORBIT_AGENT_JUDGE_LOG_PATH": record,
        "ORBIT_VERIFY_CONFIG_PATH": config,
        "ORBIT_TRAJECTORY_PATH": trajectory,
        "KEY": "secret",
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.setattr("orbit_verify._VERIFIER_DIR", tmp_path / "verifier")

    def fake(**kwargs):  # type: ignore[no-untyped-def]
        return (
            {"works": True},
            JudgeInvocation(
                id=kwargs["invocation_id"],
                kind="agent",
                name=kwargs["name"],
                adapter="codex-cli",
                adapter_version="1",
                status="completed",
                attempts=(
                    JudgeAttempt(
                        index=1,
                        mode="initial",
                        started_at="2026-07-31T00:00:00Z",
                        finished_at="2026-07-31T00:00:01Z",
                        outcome="completed",
                        model="m",
                        reasoning_effort="high",
                        endpoint_identity="https://example.test",
                        prompt_hash="sha256:" + "0" * 64,
                        schema_hash="sha256:" + "1" * 64,
                    ),
                ),
            ),
        )

    monkeypatch.setattr("orbit_verify._agents.run", fake)
    first = judge("agent", "functional", prompt="Test.")
    second = judge("agent", "functional", prompt="Test again.")
    write({"reward": float(first["works"] and second["works"]), "late": 42})
    events = [json.loads(line) for line in record.read_text().splitlines()]
    assert len([item for item in events if item["event"] == "completed"]) == 2
    assert trajectory.read_bytes() == before


@pytest.mark.needs_docker
@pytest.mark.parametrize(
    ("authentication", "override"),
    [("api-key", False), ("subscription", True), ("subscription", False)],
)
@pytest.mark.parametrize(
    ("adapter", "binary_name", "model", "model_provider"),
    (
        ("codex-cli", "codex", "gpt-5", "openai"),
        ("claude-code", "claude", "claude-sonnet-4", "anthropic"),
    ),
)
@pytest.mark.asyncio
async def test_root_agent_judge_repairs_in_place_without_republishing_mutations(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    adapter: str,
    binary_name: str,
    model: str,
    model_provider: str,
    authentication: str,
    override: bool,
) -> None:
    secret = "agent-direct-secret"
    harness = CodexCliHarness if adapter == "codex-cli" else ClaudeCodeHarness
    version = harness.default_version
    if authentication == "api-key":
        monkeypatch.setenv(f"ORBIT_{model_provider.upper()}_API_KEY", secret)
    else:
        monkeypatch.delenv(f"ORBIT_{model_provider.upper()}_API_KEY", raising=False)
        env_file = tmp_path / ".env"
        env_file.touch()
        monkeypatch.setenv("ORBIT_ENV_FILE", str(env_file))
        if adapter == "claude-code":
            monkeypatch.setenv("ORBIT_CLAUDE_CODE_OAUTH_TOKEN", secret)
        else:
            profile = tmp_path / ".orbit/auth/codex-cli/auth.json"
            profile.parent.mkdir(parents=True)
            profile.write_text(
                json.dumps(
                    {
                        "auth_mode": "chatgpt",
                        "tokens": {"access_token": secret, "account_id": "judge"},
                    }
                )
            )
            profile.chmod(0o600)
    monkeypatch.setenv(f"ORBIT_{model_provider.upper()}_BASE_URL", "https://example.test")
    task_root = scaffold_task(tmp_path / "agent-integrity")
    (task_root / "task.toml").write_text(
        (task_root / "task.toml").read_text().replace("memory_mb = 4096", "memory_mb = 512")
    )
    (task_root / "instruction.md").write_text("Write baseline to /home/user/output/result.txt\n")
    (task_root / "environment" / "fake-agent.py").write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "if '--version' in sys.argv:\n"
        f"    print(Path(sys.argv[0]).name + ' fake {version}')\n"
        "    raise SystemExit\n"
        "assert 'ORBIT_CLAUDE_CODE_OAUTH_TOKEN' not in os.environ\n"
        "assert 'ORBIT_OPENAI_API_KEY' not in os.environ\n"
        "assert not (Path(os.environ['HOME']) / '.codex/auth.json').exists()\n"
        "assert os.environ['ORBIT_AGENT_JUDGE_TOKEN']\n"
        "assert Path(os.environ['HOME']).parent == Path('/opt/orbit/verification/agent')\n"
        "assert 'ORBIT_TRAJECTORY_PATH' not in os.environ\n"
        "sys.stdin.read()\n"
        "name = Path(sys.argv[0]).name\n"
        "resumed = 'resume' in sys.argv or '--resume' in sys.argv\n"
        "if resumed:\n"
        "    verdict = {'choice':'yes','reasoning':'Observed baseline.'}\n"
        "else:\n"
        "    Path('/home/user/output/post-judge.txt').write_text('mutation')\n"
        "    verdict = {'choice':'invalid','reasoning':'repair me'}\n"
        "if name == 'codex':\n"
        "    session = 'thread-1'\n"
        "    print(json.dumps({'type':'thread.started','thread_id':session}))\n"
        "    print(json.dumps({'type':'item.completed','item':"
        "{'type':'agent_message','text':json.dumps(verdict)}}))\n"
        "else:\n"
        "    selector = '--resume' if resumed else '--session-id'\n"
        "    session = sys.argv[sys.argv.index(selector) + 1]\n"
        "    print(json.dumps({'type':'result','session_id':session,"
        "'result':json.dumps(verdict)}))\n"
    )
    (task_root / "environment" / "Dockerfile").write_text(
        f"FROM {CONTAINER_BASE}\n"
        f"COPY fake-agent.py /usr/local/bin/{binary_name}\n"
        f"RUN chmod 755 /usr/local/bin/{binary_name} "
        "&& mkdir -p /home/user/output && chown -R user:user /home/user/output\n"
    )
    (task_root / "solution" / "solve.sh").write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\nprintf baseline > /home/user/output/result.txt\n"
    )
    (task_root / "tests" / "test.sh").write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\nexec python3 verify.py\n"
    )
    (task_root / "tests" / "verify.py").write_text(
        "from orbit_verify import judge, write\n"
        "v = {}\n"
        "v['functional'] = {'no': 0.0, 'yes': 1.0}[judge('agent', 'functio"
        "nal', prompt='Inspect result.txt.', output_schema={'type': 'objec"
        "t', 'properties': {'choice': {'enum': ['no', 'yes']}, 'reasoning'"
        ": {'type': 'string'}}, 'required': ['choice', 'reasoning']})['cho"
        "ice']]\n"
        "v['reward'] = sum(v.values()) / len(v.values())\n"
        "write(v)\n"
    )
    agent = AgentJudgeConfig(
        provider=model_provider,  # type: ignore[arg-type]
        adapter=adapter,  # type: ignore[arg-type]
        version=version,
        authentication=authentication,  # type: ignore[arg-type]
        model=model,
        reasoning_effort="high",
    )
    default = agent.model_dump(exclude={"authentication"})
    verification = None
    if override:
        default["model"] = "overridden"
        verification = VerificationConfig(agent=agent)
    elif authentication == "subscription":
        verification = VerificationConfig.model_validate(
            {"agent": {"authentication": authentication}}
        )
    edit_task_config(task_root, {"verifier": {"judges": {"agent": default}}})
    task = load_tasks(task_root)[0]

    async def preinstalled(*args: object, **kwargs: object) -> str:
        # The image's fake CLI stands in for the Judge's program the engine would install.
        return f"/usr/local/bin/{binary_name}"

    monkeypatch.setattr("orbit.run.protocol.episode_protocol.install_agent_judge", preinstalled)
    gateway = Gateway()
    gateway_url = await gateway.start()
    try:
        result = await run_episode(
            task,
            EpisodeProtocol(OracleHarness()),
            provider_registry(DockerProvider()),
            run_dir=tmp_path / "runs",
            gateway=gateway,
            gateway_url=gateway_url,
            collect_artifacts=True,
            verification_config=verification,
        )
    finally:
        await gateway.stop()

    assert result.verdict.status is Status.COMPLETED, result.verdict.failure
    record = json.loads((result.run_dir / "verification.json").read_text())
    events = [
        json.loads(line) for line in (result.run_dir / "agent-judge.jsonl").read_text().splitlines()
    ]
    invocation = next(item["invocation"] for item in events if item["event"] == "completed")
    assert [attempt["outcome"] for attempt in invocation["attempts"]] == [
        "invalid",
        "completed",
    ]
    assert invocation["adapter"] == adapter
    assert invocation["attempts"][0]["model"] == model
    assert invocation["attempts"][0]["request_id"]
    assert invocation["attempts"][1]["request_id"] == invocation["attempts"][0]["request_id"]
    assert (result.run_dir / "agent-judge.jsonl").is_file()
    assert not (result.run_dir / "artifacts" / "output" / "post-judge.txt").exists()
    trajectory = AtifTrajectory.from_jsonl((result.run_dir / "trajectory.jsonl").read_bytes()).root
    assert trajectory.trajectory.agent.name == "oracle"
    assert "agent_trajectory" not in record
    for path in result.run_dir.rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes()
