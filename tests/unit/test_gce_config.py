"""The GCE leaf's settings: where it creates sandboxes, never with what credentials."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from orbit.core.config import GceProviderConfig, RunConfig, load_run_config

pytestmark = pytest.mark.unit


def _settings(*providers: str, **gce: Any) -> RunConfig:
    return RunConfig.model_validate({"sandbox": {"providers": list(providers), "gce": gce}})


def test_a_run_that_lists_gce_names_its_project_and_zones() -> None:
    settings = _settings("gce", project="orbit-evals", zones=["us-central1-a", "us-east4-c"])
    gce = settings.sandbox.gce
    assert (gce.project, gce.zones) == ("orbit-evals", ("us-central1-a", "us-east4-c"))
    assert (gce.vpc_network, gce.image_staging_bucket) == ("orbit-sandboxes", None)
    assert (gce.lifetime_hours, gce.retained_lifetime_hours) == (24, 72)
    with pytest.raises(ValidationError, match=r"needs sandbox\.gce\.project"):
        _settings("gce", zones=["us-central1-a"])
    with pytest.raises(ValidationError, match=r"needs sandbox\.gce\.zones"):
        _settings("gce", project="orbit-evals")
    # Unlisted, it needs neither: a Run without it never creates a GCE sandbox.
    assert _settings("docker:runc").sandbox.gce == GceProviderConfig()


def test_gce_settings_refuse_what_gce_would_not_take() -> None:
    refused: dict[str, dict[str, Any]] = {
        "less than or equal to 2880": {"lifetime_hours": 2881},
        "greater than or equal to 1": {"retained_lifetime_hours": 0},
        "valid integer": {"lifetime_hours": 1.5},
        "at least 1 character": {"image_staging_bucket": ""},
        "Extra inputs": {"credentials_file": "key.json"},
    }
    for reason, settings in refused.items():
        with pytest.raises(ValidationError, match=reason):
            GceProviderConfig.model_validate(settings)


def test_gce_settings_are_settable_from_the_command_line() -> None:
    settings = load_run_config(
        overrides=[
            'sandbox.providers=["gce"]',
            "sandbox.gce.project=orbit-evals",
            'sandbox.gce.zones=["northamerica-northeast2-a", "us-central1-b"]',
            "sandbox.gce.image_staging_bucket=orbit-evals-image-staging",
            "sandbox.gce.retained_lifetime_hours=168",
        ]
    )
    gce = settings.sandbox.gce
    assert gce.zones == ("northamerica-northeast2-a", "us-central1-b")
    assert gce.image_staging_bucket == "orbit-evals-image-staging"
    assert gce.retained_lifetime_hours == 168
