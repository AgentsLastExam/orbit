"""Locate the framework-owned ``orbit_verify`` package and gate runs on its Judges."""

from __future__ import annotations

import ast
import asyncio
import hashlib
import importlib.metadata
import importlib.resources
import os
import sys
from collections.abc import Iterable
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout

from orbit.core.config import AgentJudgeConfig, VerificationConfig
from orbit.core.episode import EventSink
from orbit.core.errors import ConfigError, SubscriptionCompatibilityError, TaskDefinitionError
from orbit.core.ids import content_hash
from orbit.core.sandbox import Identity, Sandbox
from orbit.core.task import Stage, Task
from orbit.run.gateway import openai_responses
from orbit.run.gateway.server import REQUEST_PATHS, Gateway
from orbit.run.gateway.session import GatewaySession, Upstream
from orbit.run.harnesses.claude_code import ClaudeCodeHarness
from orbit.run.harnesses.codex_cli import CodexCliHarness
from orbit.run.secrets import provider_endpoint
from orbit.run.subscription import (
    SubscriptionCredential,
    resolve_authentication,
    subscription_endpoint,
)
from orbit_verify import ConfigurationError, endpoint_identity, judge_route, probe_judge

__all__ = [
    "install_agent_judge",
    "installed_orbit_verify",
    "judge_endpoints",
    "judge_kinds",
    "open_judge_sessions",
    "preflight_judges",
    "resolve_judge_subscription",
    "resolved_judges",
    "verification_dirs",
    "verifier_judge_config",
]

_JUDGE_KINDS = ("llm", "agent")
#: The Agent Judge's programs: the official CLIs the Harnesses of their names run.
_JUDGE_PROGRAMS = {"codex-cli": CodexCliHarness, "claude-code": ClaudeCodeHarness}

_IGNORED = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}


def _hash_directory(directory: Path) -> str:
    entries: list[tuple[str, str]] = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or any(part in _IGNORED for part in path.parts):
            continue
        entries.append(
            (
                str(path.relative_to(directory)),
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        )
    return content_hash(entries)


def installed_orbit_verify() -> tuple[Path, str, str]:
    source = Path(str(importlib.resources.files("orbit_verify")))
    if not source.is_dir():
        raise TaskDefinitionError("installed orbit_verify package directory is unavailable")
    import fastjsonschema

    return (
        source,
        importlib.metadata.version("orbit-verify"),
        content_hash(
            {
                "orbit_verify": _hash_directory(source),
                "fastjsonschema": _hash_directory(Path(fastjsonschema.__file__).parent),
            }
        ),
    )


def verification_dirs(tasks: Iterable[Task]) -> list[Path]:
    """The verifier stages the Run runs: ``tests/``, and ``validation/`` where it validates."""
    return [
        task.folder.root / stage
        for task in tasks
        if task.folder is not None
        for stage in dict.fromkeys(
            (Stage.TESTS, task.validation_stage) if task.validates else (Stage.TESTS,)
        )
    ]


def judge_kinds(verify_dirs: Iterable[Path]) -> frozenset[str]:
    """The Judge kinds these verifiers call, from a syntax scan of their Python files.

    An imported Judge call whose kind is not a string literal could be either kind and
    counts as both. A file that does not parse is left for the verifier to report.
    """
    kinds: set[str] = set()
    for directory in verify_dirs:
        for path in sorted(directory.rglob("*.py")):
            try:
                tree = ast.parse(path.read_bytes(), filename=str(path))
            except (OSError, SyntaxError, ValueError):
                continue
            judge_names = set()
            module_names = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    module_names.update(
                        item.asname or item.name
                        for item in node.names
                        if item.name == "orbit_verify"
                    )
                if isinstance(node, ast.ImportFrom) and node.module == "orbit_verify":
                    judge_names.update(
                        item.asname or item.name for item in node.names if item.name == "judge"
                    )
            for node in ast.walk(tree):
                if not (
                    isinstance(node, ast.Call)
                    and (
                        (
                            isinstance(node.func, ast.Attribute)
                            and node.func.attr == "judge"
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id in module_names
                        )
                        or (isinstance(node.func, ast.Name) and node.func.id in judge_names)
                    )
                ):
                    continue
                kind = node.args[0] if node.args else None
                for keyword in node.keywords:
                    if keyword.arg == "kind":
                        kind = keyword.value
                if isinstance(kind, ast.Constant) and kind.value in _JUDGE_KINDS:
                    kinds.add(kind.value)
                elif not isinstance(kind, ast.Constant):
                    kinds.update(_JUDGE_KINDS)
    return frozenset(kinds)


def resolved_judges(config: VerificationConfig) -> dict[str, dict[str, str]]:
    """Each configured Judge as ``orbit_verify`` reads it: its provider's endpoint and key name.

    API-key Judges resolve their provider variables. A subscription Judge names only its
    fixed subscription endpoint and the verifier's episode token variable. An LLM Judge's
    endpoint carries its dialect's path, which is how ``orbit_verify`` learns the protocol;
    an Agent Judge's protocol follows from its CLI.
    """
    resolved: dict[str, dict[str, str]] = {}
    for kind in _JUDGE_KINDS:
        section = getattr(config, kind)
        if section is None:
            continue
        if isinstance(section, AgentJudgeConfig) and section.authentication == "subscription":
            key_var, base_url = _TOKEN_ENV[kind], subscription_endpoint(section.adapter)
        else:
            key_var, base_url = provider_endpoint(section.provider, dialect=section.dialect)
            if kind == "llm":
                base_url += REQUEST_PATHS[section.dialect]
        resolved[kind] = {
            **section.model_dump(
                mode="json", exclude={"provider", "dialect"}, exclude_defaults=True
            ),
            "base_url": base_url,
            "api_key_env": key_var,
        }
    return resolved


async def resolve_judge_subscription(
    config: VerificationConfig,
    *,
    directory: Path | None = None,
    verify_dirs: Iterable[Path] | None = None,
) -> SubscriptionCredential | None:
    """Validate a configured Agent Judge's exact CLI and prepare its Host credential."""
    judge = config.agent
    if judge is None or judge.authentication == "api-key" or config.skip:
        return None
    if verify_dirs is not None and "agent" not in judge_kinds(verify_dirs):
        return None
    pin = _JUDGE_PROGRAMS[judge.adapter].default_version
    if judge.version != pin:
        raise SubscriptionCompatibilityError(
            f"the Agent Judge's {judge.adapter} subscription requires version {pin}, "
            f"got {judge.version}"
        )
    credential = SubscriptionCredential(
        resolve_authentication(judge, directory=directory),
        cli_version=judge.version,
        dialect=judge.dialect,
    )
    await credential.preflight()
    return credential


async def _probe_codex_subscription(credential: SubscriptionCredential, model: str) -> None:
    """Check ChatGPT's streaming Responses endpoint through the Judge's actual transport."""
    gateway = Gateway(host="127.0.0.1")
    try:
        url = await gateway.start()
        session = gateway.open_session(
            GatewaySession(
                episode_id="preflight", model=model, purpose="judge", upstream=credential
            )
        )
        async with (
            ClientSession(timeout=ClientTimeout(total=60)) as client,
            client.post(
                url + REQUEST_PATHS[credential.dialect],
                headers={"Authorization": f"Bearer {session.token}"},
                json={
                    "model": model,
                    "input": [{"role": "user", "content": "Say OK."}],
                    "instructions": "Reply in one word.",
                    "store": False,
                    "stream": True,
                },
            ) as response,
        ):
            if response.status != 200:
                raise ConfigError(
                    f"Agent Judge subscription rejected {model!r} (HTTP {response.status})"
                )
            events = [await response.read()]
            _, status = openai_responses.usage_from_stream(events)
            if not openai_responses.stream_completed(events) or status != "completed":
                raise ConfigError(
                    f"Agent Judge subscription failed to stream a response for {model!r}"
                )
    except (ClientError, TimeoutError) as exc:
        raise ConfigError(f"Agent Judge subscription preflight could not reach {model!r}") from exc
    finally:
        await gateway.stop()


async def preflight_judges(verify_dirs: Iterable[Path], config: VerificationConfig) -> None:
    """Check each used Judge's credential, probing its model where the provider permits it."""
    judges = resolved_judges(config)
    for kind in sorted(judge_kinds(verify_dirs)):
        if kind not in judges:
            raise ConfigError(
                f"a selected verifier calls the {kind} Judge, but verification.{kind} "
                "is not configured"
            )
        if kind == "agent" and (subscription := await resolve_judge_subscription(config)):
            if subscription.authentication.harness == "codex-cli":
                await _probe_codex_subscription(subscription, judges[kind]["model"])
            else:
                # A setup token is for the native Claude Code client. A generic Messages
                # request cannot qualify the subscription for this model.
                print(
                    "Agent Judge: Claude Code will check model access in the verifier.",
                    file=sys.stderr,
                )
            continue
        try:
            await asyncio.to_thread(probe_judge, kind, judges[kind])
        except ConfigurationError as error:
            raise ConfigError(f"{kind} Judge preflight failed: {error}") from error


#: The variable a verifier finds each Judge's Gateway token in.
_TOKEN_ENV = {"llm": "ORBIT_LLM_JUDGE_TOKEN", "agent": "ORBIT_AGENT_JUDGE_TOKEN"}


def judge_endpoints(config: VerificationConfig) -> dict[str, str]:
    """Each configured Judge's own endpoint, which is what its provenance records.

    A verifier reaches its Judges through the Gateway, so the address it observes is the
    Gateway's, on a port that changes every run.
    """
    return {
        kind: endpoint_identity(section["base_url"])
        for kind, section in resolved_judges(config).items()
    }


def open_judge_sessions(
    gateway: Gateway,
    config: VerificationConfig,
    *,
    episode_id: str,
    trace: EventSink,
    subscription: SubscriptionCredential | None = None,
) -> dict[str, GatewaySession]:
    """Open a separate Gateway session for each Judge with an available Host credential.

    The key stays on the Host: the verifier receives only the session's token, so code the
    solver wrote cannot read a credential it could spend elsewhere. A Judge whose key is
    not set gets no session, and fails in the verifier if a Task calls it.
    """
    sessions: dict[str, GatewaySession] = {}
    for kind, section in resolved_judges(config).items():
        upstream: Upstream | SubscriptionCredential
        if section.get("authentication") == "subscription":
            if subscription is None:
                continue
            if (
                subscription.authentication.harness != section["adapter"]
                or subscription.cli_version != section["version"]
            ):
                raise SubscriptionCompatibilityError(
                    "the Agent Judge requires its configured subscription adapter and version"
                )
            upstream = subscription
        else:
            if not (key := os.environ.get(section["api_key_env"], "")):
                continue
            protocol, endpoint = judge_route(kind, section)
            upstream = Upstream(dialect=protocol, endpoint=endpoint, api_key=key)
        sessions[kind] = gateway.open_session(
            GatewaySession(
                episode_id=episode_id,
                model=section["model"],
                purpose="judge",
                upstream=upstream,
                # The Task's evaluator, not the agent it evaluates: a Judge's provider tools
                # are its own, as its CLI offers them, whatever the Task's network.
                provider_web_tools=True,
            ),
            trace=trace,
        )
    return sessions


def verifier_judge_config(
    config: VerificationConfig, tokens: dict[str, str], gateway_url: str | None
) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """The Judge configuration and environment a verifier sees: the Gateway, not the key."""
    payload = resolved_judges(config)
    env: dict[str, str] = {}
    for kind, section in tuple(payload.items()):
        token = tokens.get(kind)
        if token is None:
            if section.get("authentication") == "subscription":
                del payload[kind]
            continue
        if not gateway_url:
            raise ConfigError(
                f"the {kind} Judge needs the Gateway, which this sandbox cannot reach"
            )
        protocol, _ = judge_route(kind, section)
        base = gateway_url.rstrip("/")
        if kind == "llm":
            section["base_url"] = base + REQUEST_PATHS[protocol]
        elif section["adapter"] == "codex-cli":
            section["base_url"] = base + "/v1"
        else:
            section["base_url"] = base
        section["api_key_env"] = _TOKEN_ENV[kind]
        env[_TOKEN_ENV[kind]] = token
    return payload, env


async def install_agent_judge(
    sandbox: Sandbox, adapter: str, version: str, directory: str, *, fetch: bool
) -> str:
    """The Agent Judge's program below ``directory`` of a verifier, placed by the framework
    as its Harness places it for an agent; the path of its executable.

    With ``fetch`` the verifier downloads it; otherwise the Host uploads it, so a verifier
    with no network, npm or Node.js still has it. It is the framework's own copy, apart from
    the agent's, so nothing the agent did to its program reaches the Judge.
    """
    harness = _JUDGE_PROGRAMS[adapter](cli_version=version)
    (executable,) = await harness.place(
        sandbox, directory, identity=Identity.FRAMEWORK, fetch=fetch
    )
    return executable
