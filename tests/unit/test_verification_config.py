from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.support import write_task

from orbit.core.config import RunConfig, load_run_config
from orbit.core.errors import ConfigError
from orbit.core.taskspec import TaskConfig
from orbit.run.tasksets.manifest import load_tasks

pytestmark = pytest.mark.unit


def test_verification_sections_are_optional_and_strict() -> None:
    assert RunConfig().verification.llm is None
    assert RunConfig().verification.agent is None
    configured = RunConfig.model_validate(
        {
            "verification": {
                "llm": {
                    "provider": "anthropic",
                    "dialect": "anthropic",
                    "model": "judge-model",
                    "reasoning_effort": "medium",
                },
                "agent": {
                    "provider": "openai",
                    "adapter": "codex-cli",
                    "version": "1.2.3",
                    "model": "agent-model",
                    "reasoning_effort": "high",
                },
            }
        }
    )
    assert configured.verification.agent is not None
    assert configured.verification.agent.adapter == "codex-cli"


_LLM = {
    "provider": "openai",
    "dialect": "openai-responses",
    "model": "m",
    "reasoning_effort": "low",
}


_AGENT = {
    "provider": "anthropic",
    "adapter": "claude-code",
    "version": "1.2.3",
    "model": "reviewer",
    "reasoning_effort": "high",
}


def test_run_replaces_only_the_judge_kind_it_names(tmp_path: Path) -> None:
    judges = {"llm": _LLM, "agent": _AGENT}
    root = write_task(tmp_path / "task", config={"verifier": {"judges": judges}})
    spec = load_tasks(root)[0].spec
    defaults = RunConfig().verification.for_task(spec)
    assert defaults.llm and defaults.llm.model == "m"
    assert defaults.agent and defaults.agent.authentication == "api-key"

    llm = {**_LLM, "provider": "anthropic", "dialect": "anthropic", "model": "new"}
    run = RunConfig.model_validate({"verification": {"llm": llm}})
    effective = run.verification.for_task(spec)
    assert effective.llm == run.verification.llm
    assert effective.agent == defaults.agent
    assert run.verification.agent is None

    agent = {**_AGENT, "model": "other", "authentication": "subscription"}
    run = RunConfig.model_validate({"verification": {"agent": agent}})
    effective = run.verification.for_task(spec)
    assert effective.agent == run.verification.agent
    assert effective.llm == defaults.llm
    assert RunConfig().verification.for_task(spec) == defaults


def test_a_run_can_select_only_how_the_tasks_agent_judge_authenticates(tmp_path: Path) -> None:
    judges = {"llm": _LLM, "agent": _AGENT}
    task = write_task(tmp_path / "task", config={"verifier": {"judges": judges}})
    spec = load_tasks(task)[0].spec
    path = tmp_path / "run.toml"
    path.write_text('[verification.agent]\nauthentication = "subscription"\n')
    run = load_run_config(run_path=path)
    assert run == load_run_config(overrides=["verification.agent.authentication=subscription"])
    assert run == RunConfig.model_validate(run.model_dump(mode="json"))
    assert run.reuse_hash == RunConfig().reuse_hash
    assert run.config_hash != RunConfig().config_hash
    effective = run.verification.for_task(spec)
    assert effective.agent and effective.agent.model_dump() == {
        **_AGENT,
        "authentication": "subscription",
    }
    assert effective.llm and effective.llm.model_dump() == _LLM
    keyed = load_run_config(run_path=path, overrides=["verification.agent.authentication=api-key"])
    assert keyed.verification.for_task(spec) == RunConfig().verification.for_task(spec)
    assert keyed.reuse_hash == run.reuse_hash


def test_authentication_alone_does_not_allow_a_partial_or_incompatible_judge(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValidationError):
        RunConfig(verification={"agent": {"authentication": "subscription", "model": "typo"}})
    default = {**_AGENT, "provider": "deepseek"}
    root = write_task(tmp_path / "task", config={"verifier": {"judges": {"agent": default}}})
    run = RunConfig(verification={"agent": {"authentication": "subscription"}})
    with pytest.raises(
        ConfigError, match=r"agentslastexam/demo.*claude-code subscription requires"
    ):
        run.verification.for_task(load_tasks(root)[0].spec)


@pytest.mark.parametrize(
    "extra",
    [
        {"authentication": "subscription"},
        {"base_url": "https://example.org"},
        {"api_key_env": "KEY"},
        {"version": "latest"},
    ],
)
def test_task_judges_are_strict_and_cannot_select_credentials(extra: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match=r"verifier\.judges\.agent"):
        TaskConfig.model_validate({"verifier": {"judges": {"agent": {**_AGENT, **extra}}}})


@pytest.mark.parametrize(
    "llm",
    [
        {**_LLM, "model": ""},
        {**_LLM, "reasoning_effort": " "},
        {**_LLM, "provider": "example"},
        {**_LLM, "dialect": "gemini"},
        {key: value for key, value in _LLM.items() if key != "provider"},
        {key: value for key, value in _LLM.items() if key != "dialect"},
    ],
)
def test_invalid_judge_configuration_is_rejected(llm: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        RunConfig.model_validate({"verification": {"llm": llm}})
    with pytest.raises(ValidationError):
        TaskConfig.model_validate({"verifier": {"judges": {"llm": llm}}})


def test_judges_name_a_provider_never_a_key_or_endpoint() -> None:
    config = RunConfig.model_validate({"verification": {"llm": _LLM}})
    dumped = config.model_dump(mode="json")
    assert dumped["verification"]["llm"] == _LLM


@pytest.mark.parametrize("adapter", ["codex", "claude", "openclaw-cli", ""])
def test_agent_adapter_is_closed(adapter: str) -> None:
    with pytest.raises(ValidationError):
        RunConfig.model_validate(
            {
                "verification": {
                    "agent": {
                        "provider": "openai",
                        "adapter": adapter,
                        "version": "1.2.3",
                        "model": "m",
                        "reasoning_effort": "medium",
                    }
                }
            }
        )


@pytest.mark.parametrize(
    "field", ["base_url", "api_key_env", "profile", "gateway", "harness", "retry_count"]
)
def test_legacy_verification_fields_are_forbidden(field: str) -> None:
    with pytest.raises(ValidationError):
        RunConfig.model_validate({"verification": {"llm": {**_LLM, field: "legacy"}}})


@pytest.mark.parametrize("version", [None, "latest", "1", "1.2", "^1.2.3", "1.2.x"])
def test_agent_judge_requires_exact_numeric_semver(version: str | None) -> None:
    agent = {
        "provider": "openai",
        "adapter": "codex-cli",
        "model": "m",
        "reasoning_effort": "medium",
    }
    if version is not None:
        agent["version"] = version
    with pytest.raises(ValidationError):
        RunConfig.model_validate({"verification": {"agent": agent}})


def test_sandbox_retention_is_run_owned_and_defaults_to_destroy() -> None:
    assert RunConfig().sandbox_retention.model_dump() == {
        "solver": "destroy",
        "verifier": "destroy",
    }
    configured = RunConfig.model_validate(
        {"sandbox_retention": {"solver": "keep", "verifier": "destroy"}}
    )
    assert configured.sandbox_retention.solver == "keep"
    with pytest.raises(ValidationError):
        RunConfig.model_validate({"sandbox_retention": {"solver": "sometimes"}})


@pytest.mark.parametrize(
    ("platform", "operating_system", "directory"),
    [
        ("linux", "linux", "/logs/verifier"),
        ("win32", "windows", "C:/logs/verifier"),
        ("darwin", "macos", "/opt/orbit/logs/verifier"),
    ],
)
def test_engine_and_verifier_write_to_the_same_platform_directory(
    platform, operating_system, directory
):
    from orbit.core.taskspec import OperatingSystem
    from orbit.run.protocol.episode_protocol import _verifier_dir, _verifier_dir_command

    # Reload only the verifier package in an isolated child; do not change the
    # test runner's platform or write any framework directory on the Host.
    code = """
import importlib,json,sys
import orbit_verify
sys.platform=sys.argv[1]
importlib.reload(orbit_verify)
written=[]
orbit_verify.atomic_json=lambda path, data: written.append(path.as_posix())
orbit_verify.write({'reward':0.5})
print(json.dumps(written))
"""
    written = json.loads(subprocess.check_output([sys.executable, "-I", "-c", code, platform]))
    system = OperatingSystem(operating_system)
    assert _verifier_dir(system).as_posix() == directory
    assert written == [f"{directory}/verification.json", f"{directory}/reward.json"]
    if system is not OperatingSystem.WINDOWS:
        for remove in (False, True):
            assert _verifier_dir_command(system, remove=remove)[-2:] == [
                directory.rsplit("/", 1)[0],
                directory,
            ]


@pytest.mark.skipif(os.name != "posix", reason="POSIX verifier directory commands")
@pytest.mark.parametrize("entry", ["stale", "parent-link", "verifier-link"])
def test_posix_verifier_reset_and_remove_on_native_tools(tmp_path: Path, entry: str) -> None:
    from orbit.run.protocol.episode_protocol import _POSIX_VERIFIER_REMOVE, _POSIX_VERIFIER_RESET

    parent, verifier = tmp_path / "logs", tmp_path / "logs/verifier"
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_text("unchanged")
    if entry == "parent-link":
        parent.symlink_to(outside, target_is_directory=True)
    else:
        parent.mkdir(mode=0o777)
        if entry == "verifier-link":
            verifier.symlink_to(outside, target_is_directory=True)
        else:
            verifier.mkdir(mode=0o777)
            (verifier / "reward.json").write_text('{"reward":1}')

    # Exercise native BSD/GNU utilities without sudo or Host framework paths.
    # Only the ownership target changes to the test runner's own account.
    reset = _POSIX_VERIFIER_RESET.replace("chown -- 0:0", f"chown -- {os.getuid()}:{os.getgid()}")
    subprocess.run(["sh", "-c", reset, "sh", str(parent), str(verifier)], check=True)
    assert not parent.is_symlink() and not verifier.is_symlink()
    assert parent.stat().st_uid == os.getuid() and parent.stat().st_mode & 0o022 == 0
    assert verifier.stat().st_uid == os.getuid() and verifier.stat().st_mode & 0o777 == 0o700
    assert not list(verifier.iterdir())
    subprocess.run(
        ["sh", "-c", _POSIX_VERIFIER_REMOVE, "sh", str(parent), str(verifier)], check=True
    )
    assert not verifier.exists()
    assert list(outside.iterdir()) == [sentinel]
    assert sentinel.read_text() == "unchanged"
