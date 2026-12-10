from __future__ import annotations

import asyncio
import base64
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from orbit.core.config import AgentConfig, load_run_config
from orbit.core.errors import (
    AgentError,
    SubscriptionAuthenticationError,
    SubscriptionCompatibilityError,
    SubscriptionEntitlementError,
    SubscriptionProfileError,
    SubscriptionUnavailableError,
)
from orbit.core.lock import AuthenticationProvenance
from orbit.run.cli.main import app
from orbit.run.subscription import (
    SubscriptionCredential,
    antigravity_model,
    classify_subscription_error,
    resolve_authentication,
)

pytestmark = pytest.mark.unit


def isolated_auth_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    environment = tmp_path / ".env"
    environment.write_text("")
    monkeypatch.setenv("ORBIT_ENV_FILE", str(environment))
    return tmp_path / ".orbit" / "auth"


def jwt(expires_in: int = 3600) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": int(time.time()) + expires_in}).encode()
    ).rstrip(b"=")
    return f"x.{payload.decode()}.x"


def codex_profile(path: Path, *, expires_in: int = 3600) -> None:
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "access_token": jwt(expires_in),
                    "account_id": "account-1",
                    "refresh_token": "refresh-1",
                },
            }
        )
    )
    path.chmod(0o600)


def grok_profile(path: Path, *, expires_in: int = 3600) -> None:
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "login": {
                    "key": jwt(expires_in),
                    "refresh_token": "refresh-1",
                    "oidc_issuer": "https://auth.x.ai",
                    "oidc_client_id": "client-1",
                    "principal_type": "User",
                    "principal_id": "user-1",
                }
            }
        )
    )
    path.chmod(0o600)


def test_run_help_describes_authentication_selection() -> None:
    result = CliRunner().invoke(app, ["run", "--help"])

    assert result.exit_code == 0
    assert "--auth" in result.output
    assert all(value in result.output for value in ("auto", "api-key", "subscription"))


def test_authentication_defaults_to_auto_and_tracks_source(tmp_path: Path) -> None:
    run = tmp_path / "run.toml"
    run.write_text("[agent]\nname='codex-cli'\nauthentication='subscription'\n")

    default = load_run_config()
    configured = load_run_config(run_path=run)
    overridden = load_run_config(run_path=run, overrides=["agent.authentication='api-key'"])

    assert default.agent.authentication == "auto"
    assert default.authentication_source == "default"
    assert configured.authentication_source == "run"
    assert overridden.authentication_source == "cli"


def test_auto_ignores_the_users_default_codex_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    codex_profile(home / ".codex" / "auth.json")
    isolated_auth_root(tmp_path, monkeypatch)
    monkeypatch.setenv("HOME", str(home))

    auth = resolve_authentication(AgentConfig(name="codex-cli", authentication="auto"))

    assert auth.mode == "api-key"
    assert auth.profile is None


def test_auto_selects_only_the_isolated_codex_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = isolated_auth_root(tmp_path, monkeypatch) / "codex-cli" / "auth.json"
    codex_profile(profile)

    auth = resolve_authentication(AgentConfig(name="codex-cli", authentication="auto"))

    assert auth.mode == "subscription"
    assert auth.profile == profile
    assert auth.profile_slot_id and auth.profile_slot_id.startswith("sha256:")


def test_all_subscription_harnesses_use_the_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolated_auth_root(tmp_path, monkeypatch)
    monkeypatch.setenv("ORBIT_CLAUDE_CODE_OAUTH_TOKEN", "oauth-token")

    auth = resolve_authentication(AgentConfig(name="claude-code", authentication="subscription"))
    provenance = auth.provenance(source="cli", cli_version="2.1.227")

    assert provenance.transport == "gateway"
    assert provenance.credential_exposed_to_agent is False
    assert provenance.gateway_observability == "available"


def test_explicit_subscription_requires_an_isolated_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    isolated_auth_root(tmp_path, monkeypatch)

    with pytest.raises(SubscriptionUnavailableError, match="CODEX_HOME"):
        resolve_authentication(AgentConfig(name="codex-cli", authentication="subscription"))


async def test_subscription_rejects_malformed_profile_before_provisioning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = isolated_auth_root(tmp_path, monkeypatch) / "grok-build" / "auth.json"
    profile.parent.mkdir(parents=True)
    profile.write_text("not-json")
    profile.chmod(0o600)
    resolved = resolve_authentication(AgentConfig(name="grok-build", authentication="subscription"))
    credential = SubscriptionCredential(resolved, cli_version="0.2.112", dialect="openai-responses")

    with pytest.raises(SubscriptionProfileError, match="grok login"):
        await credential.preflight()


def test_subscription_is_explicitly_unsupported_for_other_harnesses() -> None:
    with pytest.raises(SubscriptionUnavailableError, match="does not support"):
        resolve_authentication(AgentConfig(name="openclaw-cli", authentication="subscription"))


@pytest.mark.parametrize(
    ("detail", "error_type"),
    [
        ("401 Unauthorized: login required", SubscriptionAuthenticationError),
        ("error: unexpected argument --print", SubscriptionCompatibilityError),
        ("The requested model is not available for this account", SubscriptionEntitlementError),
        # The Gateway, which saw the provider's response, decides a provider failure.
        ("429 rate limit: weekly quota reached", AgentError),
    ],
)
def test_provider_failures_are_typed_without_api_fallback(
    detail: str, error_type: type[Exception]
) -> None:
    assert isinstance(classify_subscription_error("codex-cli", detail), error_type)


def test_authentication_provenance_has_no_raw_credential_field() -> None:
    record = AuthenticationProvenance(
        requested="auto",
        effective="subscription",
        selection_source="default",
        provider="openai",
        profile_slot_id="sha256:" + "a" * 64,
        transport="gateway",
        credential_exposed_to_agent=False,
        gateway_observability="available",
        validated_cli_version="0.146.0",
    )

    payload = record.model_dump(mode="json")
    assert not ({"token", "secret", "credential_value", "profile_path"} & payload.keys())


async def test_codex_credential_supplies_host_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = isolated_auth_root(tmp_path, monkeypatch) / "codex-cli" / "auth.json"
    codex_profile(profile)
    resolved = resolve_authentication(AgentConfig(name="codex-cli", authentication="subscription"))
    credential = SubscriptionCredential(resolved, cli_version="0.146.0", dialect="openai-responses")

    await credential.preflight()
    headers = await credential.headers()

    assert headers["authorization"].startswith("Bearer ")
    assert headers["ChatGPT-Account-ID"] == "account-1"
    assert credential.upstream_path == "/responses"


async def test_expired_grok_token_is_refreshed_under_the_profile_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = isolated_auth_root(tmp_path, monkeypatch) / "grok-build" / "auth.json"
    grok_profile(profile, expires_in=-1)
    resolved = resolve_authentication(AgentConfig(name="grok-build", authentication="subscription"))
    credential = SubscriptionCredential(resolved, cli_version="0.2.112", dialect="openai-responses")

    async def refreshed(payload: dict[str, object]) -> dict[str, object]:
        payload["login"]["key"] = jwt()  # type: ignore[index]
        return payload

    monkeypatch.setattr(credential, "_refresh_payload", refreshed)
    await credential.preflight()

    headers = await credential.headers()
    assert headers["X-XAI-Token-Auth"] == "xai-grok-cli"
    assert json.loads(profile.read_text())["login"]["key"] != jwt(-1)
    assert profile.stat().st_mode & 0o777 == 0o600


async def test_concurrent_refreshes_take_the_profile_lock_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = isolated_auth_root(tmp_path, monkeypatch) / "grok-build" / "auth.json"
    grok_profile(profile, expires_in=-1)
    resolved = resolve_authentication(AgentConfig(name="grok-build", authentication="subscription"))
    credential = SubscriptionCredential(resolved, cli_version="0.2.112", dialect="openai-responses")
    locks = 0
    refreshes = 0
    take_lock = credential._lock_profile

    def counted_lock(path: Path) -> object:
        nonlocal locks
        locks += 1
        return take_lock(path)

    async def refreshed(payload: dict[str, object]) -> dict[str, object]:
        nonlocal refreshes
        refreshes += 1
        await asyncio.sleep(0.05)
        payload["login"]["key"] = jwt()  # type: ignore[index]
        return payload

    monkeypatch.setattr(credential, "_lock_profile", counted_lock)
    monkeypatch.setattr(credential, "_refresh_payload", refreshed)
    results = await asyncio.wait_for(
        asyncio.gather(*(credential.refresh() for _ in range(8))), timeout=10
    )

    assert all(results)
    assert (locks, refreshes) == (1, 1)


@pytest.mark.parametrize("separate_credentials", [False, True])
async def test_delayed_401_reuses_the_replacement_for_its_rejected_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, separate_credentials: bool
) -> None:
    profile = isolated_auth_root(tmp_path, monkeypatch) / "codex-cli" / "auth.json"
    codex_profile(profile)
    resolved = resolve_authentication(AgentConfig(name="codex-cli", authentication="subscription"))
    first = SubscriptionCredential(resolved, cli_version="0.146.0", dialect="openai-responses")
    late = (
        SubscriptionCredential(resolved, cli_version="0.146.0", dialect="openai-responses")
        if separate_credentials
        else first
    )
    await first.preflight()
    await late.preflight()
    rejected = (await late.headers())["authorization"].removeprefix("Bearer ")
    refreshes = 0

    async def replace_token(self: SubscriptionCredential, payload: dict) -> dict:
        nonlocal refreshes
        refreshes += 1
        payload["tokens"]["access_token"] = f"replacement-{refreshes}"
        return payload

    monkeypatch.setattr(SubscriptionCredential, "_refresh_payload", replace_token)
    assert await first.refresh(rejected_token=rejected)
    # Both requests left with the old token. The second rejection arrived after the
    # first request completed its refresh, possibly in another Gateway.
    assert await late.refresh(rejected_token=rejected)
    assert (await late.headers())["authorization"] == "Bearer replacement-1"
    assert refreshes == 1


async def test_profile_permissions_are_checked_before_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = isolated_auth_root(tmp_path, monkeypatch) / "grok-build" / "auth.json"
    grok_profile(profile)
    profile.chmod(0o644)
    resolved = resolve_authentication(AgentConfig(name="grok-build", authentication="subscription"))
    credential = SubscriptionCredential(resolved, cli_version="0.2.112", dialect="openai-responses")

    with pytest.raises(SubscriptionProfileError, match="0600"):
        await credential.preflight()


def antigravity_profile(path: Path, *, expires_in: int = 3600) -> None:
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "auth_method": "consumer",
                "id_token_email": "operator@example.invalid",
                "token": {
                    "access_token": "agy-access",
                    "refresh_token": "agy-refresh",
                    "token_type": "Bearer",
                    "expiry": (datetime.now(UTC) + timedelta(seconds=expires_in)).isoformat(),
                },
            }
        )
    )
    path.chmod(0o600)


def antigravity_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, expires_in: int = 3600
) -> SubscriptionCredential:
    root = isolated_auth_root(tmp_path, monkeypatch)
    profile = root / "antigravity-cli/.gemini/antigravity-cli/antigravity-oauth-token"
    antigravity_profile(profile, expires_in=expires_in)
    resolved = resolve_authentication(
        AgentConfig(name="antigravity-cli", authentication="subscription")
    )
    return SubscriptionCredential(resolved, cli_version="1.5.22", dialect="gemini")


async def test_antigravity_native_profile_supplies_only_host_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = antigravity_credential(tmp_path, monkeypatch)
    await credential.preflight()

    assert await credential.headers() == {"authorization": "Bearer agy-access"}
    assert credential.upstream == "https://daily-cloudcode-pa.googleapis.com"
    assert credential.upstream_path == "/v1internal:streamGenerateContent"
    assert credential.authentication.provider == "gemini"
    record = credential.authentication.provenance(source="cli", cli_version="1.5.22")
    assert record.provider == "gemini"
    assert record.transport == "gateway"
    assert not record.credential_exposed_to_agent
    assert "agy-access" not in repr(credential.authentication)
    assert "agy-refresh" not in record.model_dump_json()


def test_antigravity_auto_does_not_discover_ambient_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    antigravity_profile(home / ".gemini/antigravity-cli/antigravity-oauth-token")
    isolated_auth_root(tmp_path, monkeypatch)
    monkeypatch.setenv("HOME", str(home))

    assert resolve_authentication(AgentConfig(name="antigravity-cli")).mode == "api-key"
    with pytest.raises(SubscriptionUnavailableError, match="agy login"):
        resolve_authentication(AgentConfig(name="antigravity-cli", authentication="subscription"))


@pytest.mark.parametrize(
    ("section", "field", "value", "message"),
    [
        (None, "auth_method", "business", "personal login"),
        ("token", "access_token", "", "access_token"),
        ("token", "expiry", "not-a-timestamp", "valid expiry"),
        ("token", "expiry", "2026-12-01T00:00:00", "valid expiry"),
        ("token", "token_type", 42, "Bearer"),
        ("token", "token_type", "Basic", "Bearer"),
    ],
)
async def test_antigravity_rejects_malformed_native_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    section: str | None,
    field: str,
    value: object,
    message: str,
) -> None:
    credential = antigravity_credential(tmp_path, monkeypatch)
    profile = credential.authentication.profile
    assert profile is not None
    payload = json.loads(profile.read_text())
    (payload[section] if section else payload)[field] = value
    profile.write_text(json.dumps(payload))

    with pytest.raises(SubscriptionProfileError, match=message):
        await credential.preflight()


def test_antigravity_bad_login_refuses_public_run_before_provider_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = antigravity_credential(tmp_path, monkeypatch)
    assert credential.authentication.profile is not None
    credential.authentication.profile.write_text("malformed-private-profile")

    def forbidden_provider(*args: object, **kwargs: object) -> None:
        pytest.fail("a malformed login reached Provider creation")

    monkeypatch.setattr("orbit.run.cli.tasks.ProviderRegistry", forbidden_provider)
    result = CliRunner().invoke(
        app,
        ["run", str(tmp_path / "task"), "--agent", "antigravity-cli", "--auth", "subscription"],
    )
    assert result.exit_code != 0
    assert "agy login" in result.output
    assert "malformed-private-profile" not in result.output


async def test_antigravity_native_refresh_has_no_task_or_ambient_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = antigravity_credential(tmp_path, monkeypatch, expires_in=-1)
    profile = credential.authentication.profile
    assert profile is not None
    monkeypatch.setenv("GEMINI_API_KEY", "ambient-api-key")
    monkeypatch.setenv("AGY_ADC_AUTH", "ambient-adc")
    monkeypatch.setattr("orbit.run.subscription.shutil.which", lambda name: "/trusted/bin/agy")
    seen: list[Path] = []

    async def spawn(*argv: str, **kwargs: object):
        assert argv == ("/trusted/bin/agy", "usage", "--json")
        assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == asyncio.subprocess.DEVNULL
        environment = kwargs["env"]
        assert "GEMINI_API_KEY" not in environment
        assert "AGY_ADC_AUTH" not in environment
        home = Path(environment["HOME"])
        assert home == kwargs["cwd"]
        assert home != profile.parents[2]
        seen.append(home)
        native_profile = home / ".gemini/antigravity-cli/antigravity-oauth-token"
        payload = json.loads(native_profile.read_text())
        assert payload["token"]["expiry"] == "1970-01-01T00:00:00Z"
        assert native_profile.stat().st_mode & 0o777 == 0o600
        payload["token"]["access_token"] = "renewed-access"
        payload["token"]["refresh_token"] = "rotated-refresh"
        payload["token"]["expiry"] = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        native_profile.write_text(json.dumps(payload))

        class NativeProcess:
            returncode = 0

            async def wait(self) -> int:
                return self.returncode

        return NativeProcess()

    monkeypatch.setattr("orbit.run.subscription.asyncio.create_subprocess_exec", spawn)
    await credential.preflight()
    assert await credential.headers() == {"authorization": "Bearer renewed-access"}
    stored = json.loads(profile.read_text())
    assert stored["token"]["refresh_token"] == "rotated-refresh"
    assert profile.stat().st_mode & 0o777 == 0o600
    assert len(seen) == 1
    assert not seen[0].exists()


async def test_antigravity_refresh_failure_preserves_original_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = antigravity_credential(tmp_path, monkeypatch, expires_in=-1)
    profile = credential.authentication.profile
    assert profile is not None
    original = profile.read_bytes()
    monkeypatch.setattr("orbit.run.subscription.shutil.which", lambda name: None)

    with pytest.raises(SubscriptionAuthenticationError, match="could not be refreshed"):
        await credential.preflight()
    assert profile.read_bytes() == original


async def test_concurrent_antigravity_refreshes_reuse_one_renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = antigravity_credential(tmp_path, monkeypatch)
    second = SubscriptionCredential(first.authentication, cli_version="1.5.22", dialect="gemini")
    await first.preflight()
    await second.preflight()
    refreshed = 0

    async def renew(self: SubscriptionCredential, payload: dict) -> dict:
        nonlocal refreshed
        refreshed += 1
        await asyncio.sleep(0.01)
        payload["token"]["access_token"] = "replacement"
        return payload

    monkeypatch.setattr(SubscriptionCredential, "_refresh_payload", renew)
    assert all(
        await asyncio.gather(
            first.refresh(rejected_token="agy-access"),
            second.refresh(rejected_token="agy-access"),
            first.refresh(rejected_token="agy-access"),
        )
    )
    assert refreshed == 1
    assert (
        await first.headers() == await second.headers() == {"authorization": "Bearer replacement"}
    )


@pytest.mark.parametrize(
    ("model", "effort", "expected"),
    [
        ("gemini-4-neon", "high", "gemini-4-neon-high"),
        ("gemini-4-neon", "xhigh", "gemini-4-neon-xhigh"),
        ("gemini-4-neon-xhigh", "high", "gemini-4-neon-xhigh"),
        ("gemini-4-neon-low", "default", "gemini-4-neon-low"),
        ("gemini-4-neon-low", "low", "gemini-4-neon-low"),
    ],
)
def test_antigravity_native_model_mapping(model: str, effort: str, expected: str) -> None:
    assert antigravity_model(model, effort) == expected


@pytest.mark.parametrize(
    ("model", "effort"),
    [
        ("gemini-4-neon", "unknown"),
        ("gemini-4-neon-low", "xhigh"),
        ("gemini-4-neon", "default"),
    ],
)
def test_antigravity_conflicting_native_model_settings_fail(model: str, effort: str) -> None:
    with pytest.raises(SubscriptionCompatibilityError):
        antigravity_model(model, effort)


async def test_antigravity_refresh_timeout_cleans_up_native_process_and_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential = antigravity_credential(tmp_path, monkeypatch, expires_in=-1)
    profile = credential.authentication.profile
    assert profile is not None
    original = profile.read_bytes()
    monkeypatch.setattr("orbit.run.subscription.shutil.which", lambda name: "/trusted/bin/agy")
    seen: list[Path] = []

    class NativeProcess:
        returncode = None
        killed = False

        async def wait(self) -> int:
            if not self.killed:
                raise TimeoutError
            self.returncode = -9
            return self.returncode

        def kill(self) -> None:
            self.killed = True

    process = NativeProcess()

    async def spawn(*argv: str, **kwargs: object):
        seen.append(Path(kwargs["env"]["HOME"]))
        return process

    monkeypatch.setattr("orbit.run.subscription.asyncio.create_subprocess_exec", spawn)
    with pytest.raises(SubscriptionAuthenticationError, match="could not be refreshed"):
        await credential.preflight()
    assert process.killed
    assert profile.read_bytes() == original
    assert len(seen) == 1 and not seen[0].exists()
