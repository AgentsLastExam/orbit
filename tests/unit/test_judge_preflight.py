from __future__ import annotations

from importlib import import_module
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from tests.support import rounds_task, write_task

from orbit.core.config import RunConfig, VerificationConfig
from orbit.core.errors import ConfigError
from orbit.run import verification
from orbit.run.harnesses.claude_code import ClaudeCodeHarness
from orbit.run.scaffold import scaffold_task
from orbit.run.tasksets.manifest import ManifestTask, load_tasks
from orbit.run.verification import judge_kinds, preflight_judges
from orbit_verify import ConfigurationError

pytestmark = pytest.mark.unit

LLM = {
    "provider": "openai",
    "dialect": "openai-chat-completions",
    "model": "judge-model",
    "reasoning_effort": "medium",
}


def verifier(root: Path, source: str) -> Path:
    directory = root / "tests"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "verify.py").write_text(source)
    return directory


def judged(root: Path, kind: str, *, model: str | None = None) -> ManifestTask:
    config = {"verifier": {"judges": {"llm": {**LLM, "model": model}}}} if model else {}
    write_task(root, config=config, name=f"agentslastexam/{root.name}")
    verifier(root, f'from orbit_verify import judge\njudge("{kind}", "q")\n')
    return load_tasks(root)[0]


def test_judge_kinds_are_read_from_the_verifier_source(tmp_path: Path) -> None:
    llm = verifier(
        tmp_path / "a",
        'from orbit_verify import judge\njudge("llm", "quality", prompt="p", output_schema=s)\n',
    )
    agent = verifier(
        tmp_path / "b", 'from orbit_verify import judge\njudge(kind="agent", name="works")\n'
    )
    plain = verifier(tmp_path / "c", 'v.check("exists", result)\n')
    broken = verifier(tmp_path / "d", "def broken(:\n")
    assert judge_kinds([llm]) == {"llm"}
    assert judge_kinds([agent, plain, broken]) == {"agent"}
    assert judge_kinds([plain, broken]) == frozenset()


def test_a_judge_kind_chosen_at_run_time_counts_as_both(tmp_path: Path) -> None:
    dynamic = verifier(
        tmp_path, "import orbit_verify as av\nfor kind in kinds:\n    av.judge(kind, name)\n"
    )
    assert judge_kinds([dynamic]) == {"llm", "agent"}


@pytest.mark.asyncio
async def test_preflight_probes_each_used_kind_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probed = []
    monkeypatch.setattr(
        verification, "probe_judge", lambda kind, config: probed.append((kind, config))
    )
    monkeypatch.setenv("ORBIT_OPENAI_BASE_URL", "https://judge.test/")
    tasks = [judged(tmp_path / name, "llm", model=name) for name in ("a", "b")]
    await preflight_judges(tasks, VerificationConfig.model_validate({"llm": LLM}))
    assert probed == [
        (
            "llm",
            {
                "model": "judge-model",
                "reasoning_effort": "medium",
                "base_url": "https://judge.test/v1/chat/completions",
                "api_key_env": "ORBIT_OPENAI_API_KEY",
            },
        )
    ]


@pytest.mark.asyncio
async def test_preflight_checks_each_task_default_once_and_never_lends_it_to_another_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probed = []
    monkeypatch.setattr(verification, "probe_judge", lambda _, judge: probed.append(judge["model"]))
    tasks = [
        judged(tmp_path / name, "llm", model=model)
        for name, model in (("a", "first"), ("b", "first"), ("c", "second"))
    ]
    await preflight_judges(tasks, VerificationConfig(skip=True))
    assert not probed
    await preflight_judges(tasks, VerificationConfig())
    assert probed == ["first", "second"]
    with pytest.raises(ConfigError, match=r"agentslastexam/missing .*verification\.llm"):
        await preflight_judges(
            [tasks[0], judged(tmp_path / "missing", "llm")], VerificationConfig()
        )


@pytest.mark.asyncio
async def test_preflight_uses_a_task_default_in_validation_only_when_the_round_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = rounds_task(
        tmp_path, verifier={"judges": {"llm": LLM}, "validation": {"timeout_sec": 60}}
    )
    (task.folder.root / "validation/judge.py").write_text(
        'from orbit_verify import judge\njudge("llm", prompt="review")'
    )
    probed = []
    monkeypatch.setattr(verification, "probe_judge", lambda _, judge: probed.append(judge["model"]))
    await preflight_judges([task], VerificationConfig())
    assert not probed
    task.validations = 1
    await preflight_judges([task], VerificationConfig())
    assert probed == ["judge-model"]


@pytest.mark.asyncio
async def test_preflight_rejects_a_missing_or_unreachable_judge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks = [judged(tmp_path / "task", "llm")]
    with pytest.raises(ConfigError, match=r"verification\.llm is not configured"):
        await preflight_judges(tasks, VerificationConfig())

    def unreachable(kind: str, config: dict[str, str]) -> None:
        raise ConfigurationError("Judge endpoint judge.test is unavailable")

    monkeypatch.setattr(verification, "probe_judge", unreachable)
    with pytest.raises(ConfigError, match=r"llm Judge preflight failed: .*unavailable"):
        await preflight_judges(tasks, VerificationConfig.model_validate({"llm": LLM}))


@pytest.mark.asyncio
async def test_run_stops_before_any_image_or_agent_when_its_judge_is_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    task_cli = import_module("orbit.run.cli.tasks")
    task_path = scaffold_task(tmp_path / "task")
    (task_path / "tests" / "judged.py").write_text(
        'from orbit_verify import judge\njudge("llm", "quality")\n'
    )
    prepare = AsyncMock(side_effect=AssertionError("must not prepare images"))
    monkeypatch.setattr(task_cli, "_prepare_images", prepare)
    code = await task_cli._run_one(str(task_path), RunConfig(), tmp_path / "runs")
    assert code == task_cli.EXIT_BAD_REFERENCE
    assert "verification.llm is not configured" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()


def test_preflight_recognizes_aliases_and_ignores_task_owned_methods(tmp_path):
    path = verifier(
        tmp_path,
        "from orbit_verify import judge as assess\n"
        'assess("llm", prompt="p")\n'
        "custom.judge(image, reference)\n",
    )
    assert judge_kinds([path]) == {"llm"}


@pytest.mark.asyncio
async def test_authentication_alone_requires_a_default_only_for_agent_judge_calls(
    tmp_path: Path,
) -> None:
    config = VerificationConfig.model_validate({"agent": {"authentication": "subscription"}})
    plain = load_tasks(scaffold_task(tmp_path / "plain"))
    await preflight_judges(plain, config)
    assert not config.for_task(plain[0].spec).needs_gateway
    with pytest.raises(ConfigError, match=r"missing.*verifier\.judges\.agent"):
        await preflight_judges([judged(tmp_path / "missing", "agent")], config)


@pytest.mark.asyncio
async def test_subscription_judge_preflight_needs_the_native_login_only_when_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ORBIT_CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("ORBIT_ANTHROPIC_API_KEY", "different-account")
    agent = {
        "provider": "anthropic",
        "adapter": "claude-code",
        "version": ClaudeCodeHarness.default_version,
        "authentication": "subscription",
        "model": "requested-model",
        "reasoning_effort": "high",
    }
    with pytest.raises(ValueError, match="requires provider"):
        VerificationConfig.model_validate({"agent": {**agent, "provider": "deepseek"}})
    with pytest.raises(ValueError):
        VerificationConfig.model_validate({"llm": {**LLM, "authentication": "subscription"}})
    config = VerificationConfig.model_validate({"agent": agent})
    await preflight_judges(load_tasks(scaffold_task(tmp_path / "plain")), config)
    tasks = [judged(tmp_path / "judged", "agent")]
    with pytest.raises(ConfigError, match=r"subscription profile .* absent"):
        await preflight_judges(tasks, config)
    monkeypatch.setenv("ORBIT_CLAUDE_CODE_OAUTH_TOKEN", "host-login")
    # Any exact CLI version, as for a solver on the same subscription.
    await preflight_judges(
        tasks, VerificationConfig.model_validate({"agent": {**agent, "version": "0.0.1"}})
    )


@pytest.mark.asyncio
async def test_reverification_stops_before_sandbox_work_without_its_judge_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    task_cli = import_module("orbit.run.cli.tasks")
    monkeypatch.setattr(task_cli, "_retained_source_episodes", lambda _: ())
    monkeypatch.delenv("ORBIT_CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("ORBIT_ANTHROPIC_API_KEY", "different-account")
    task_path = scaffold_task(tmp_path / "task")
    (task_path / "tests" / "judged.py").write_text(
        'from orbit_verify import judge\njudge("agent", "q")'
    )
    settings = RunConfig.model_validate(
        {
            "agent": {"name": "nop"},
            "verification": {
                "agent": {
                    "provider": "anthropic",
                    "adapter": "claude-code",
                    "authentication": "subscription",
                    "version": ClaudeCodeHarness.default_version,
                    "model": "m",
                    "reasoning_effort": "high",
                }
            },
        }
    )
    code = await task_cli._reverify(
        str(task_path), tmp_path / "source", settings, tmp_path / "runs"
    )
    assert code == task_cli.EXIT_BAD_REFERENCE
    assert "subscription profile" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()
