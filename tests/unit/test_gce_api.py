"""The Compute Engine REST client: operations waited for, GCE's codes classified, a change
never done twice, and the access token gcloud gives."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from orbit.core.errors import ConfigError, ProviderStartError
from orbit.run.providers.gce import api as gce_api
from orbit.run.providers.gce.api import (
    GceApi,
    GceError,
    GcloudToken,
    label_value,
    resource_name,
    stderr_tail,
)

pytestmark = pytest.mark.unit

PROJECT = "orbit-evals"
ZONE = "us-central1-a"
ROOT = f"/projects/{PROJECT}"
INSTANCES = f"{ROOT}/zones/{ZONE}/instances"
TOKEN = "ya29.secret-token-that-must-not-leak"


class FixedToken(GcloudToken):
    """A token without gcloud; counts how often it was asked for a new one."""

    def __init__(self) -> None:
        super().__init__()
        self.fetches = 0

    async def get(self) -> str:
        if self._token is None:
            self.fetches += 1
            self._token = f"{TOKEN}-{self.fetches}"
        return self._token


Handler = Callable[[web.Request], web.StreamResponse]


class Fake:
    """A Compute Engine look-alike that records what it was asked and answers from a script."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, str], Any]] = []
        self.answers: dict[tuple[str, str], list[Handler]] = {}

    def on(self, method: str, path: str, *handlers: Handler) -> None:
        self.answers[(method, path)] = list(handlers)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.json() if request.can_read_body else None
        self.calls.append((request.method, request.path, dict(request.query), body))
        assert request.headers["Authorization"].startswith(f"Bearer {TOKEN}")
        script = self.answers.get((request.method, request.path))
        if not script:
            return gce_error(404, "notFound", f"The resource '{request.path}' was not found")
        handler = script.pop(0) if len(script) > 1 else script[0]
        return handler(request)

    def paths(self, method: str | None = None) -> list[str]:
        return [path for verb, path, _, _ in self.calls if method in (None, verb)]


def respond(status: int = 200, body: object = None, **headers: str) -> Handler:
    return lambda request: web.json_response(body, status=status, headers=headers)


def gce_error(status: int, reason: str, message: str, **headers: str) -> web.Response:
    body = {"error": {"code": status, "message": message, "errors": [{"reason": reason}]}}
    return web.json_response(body, status=status, headers=headers)


def refuse(status: int, reason: str, message: str = "refused", **headers: str) -> Handler:
    return lambda request: gce_error(status, reason, message, **headers)


def operation(
    name: str, status: str = "RUNNING", *, zone: str | None = ZONE, **fields: Any
) -> dict[str, Any]:
    scope = f"https://www.googleapis.com/compute/v1/projects/{PROJECT}"
    found: dict[str, Any] = {"name": name, "status": status, **fields}
    if zone:
        found["zone"] = f"{scope}/zones/{zone}"
    return found


def waits(name: str, *, zone: str | None = ZONE) -> tuple[str, str]:
    scope = f"{ROOT}/zones/{zone}" if zone else f"{ROOT}/global"
    return ("POST", f"{scope}/operations/{name}/wait")


@pytest.fixture
async def gce() -> AsyncIterator[tuple[GceApi, Fake, FixedToken]]:
    fake = Fake()
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", fake.handle)
    token = FixedToken()
    async with TestServer(app) as server:
        yield GceApi(PROJECT, token=token, base_url=str(server.make_url(""))), fake, token


# --- operations ---


async def test_a_change_waits_for_its_operation_and_names_itself_once(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    """A create retried after an unavailable answer carries the same requestId, so GCE makes
    one instance."""
    api, fake, _ = gce
    fake.on(
        "POST",
        INSTANCES,
        refuse(503, "backendError", "try later", **{"Retry-After": "0"}),
        respond(200, operation("op-1", targetLink="https://x/instances/orbit-a")),
    )
    fake.on(
        *waits("op-1"),
        respond(200, operation("op-1", "RUNNING")),
        respond(200, operation("op-1", "DONE", targetLink="https://x/instances/orbit-a")),
    )
    done = await api.insert_instance(ZONE, {"name": "orbit-a"})
    assert done["status"] == "DONE"
    inserts = [call for call in fake.calls if call[1] == INSTANCES]
    assert len(inserts) == 2 and inserts[0][3] == {"name": "orbit-a"}
    assert inserts[0][2]["requestId"] == inserts[1][2]["requestId"]
    assert fake.paths("POST").count(waits("op-1")[1]) == 2
    # A caller that repeats a create whose outcome it lost names the first one's id.
    fake.calls.clear()
    fake.on("POST", INSTANCES, respond(200, operation("op-1", "DONE")))
    await api.insert_instance(ZONE, {"name": "orbit-a"}, request_id="first-attempt")
    assert fake.calls[0][2]["requestId"] == "first-attempt"


async def test_a_capacity_error_after_the_instance_appeared_names_it(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    """The create's operation fails after GCE accepted it, with GCE's codes."""
    api, fake, _ = gce
    link = f"https://www.googleapis.com/compute/v1{INSTANCES}/orbit-gpu"
    failed = operation(
        "op-2",
        "DONE",
        targetLink=link,
        httpErrorStatusCode=503,
        error={
            "errors": [
                {
                    "code": "ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS",
                    "message": "A g2-standard-4 VM instance is currently unavailable.",
                    "errorDetails": [{"errorInfo": {"reason": "gpu_availability"}}],
                }
            ]
        },
    )
    fake.on("POST", INSTANCES, respond(200, operation("op-2", targetLink=link)))
    fake.on(*waits("op-2"), respond(200, failed))
    with pytest.raises(GceError, match="currently unavailable") as raised:
        await api.insert_instance(ZONE, {"name": "orbit-gpu"})
    error = raised.value
    assert error.capacity and not error.not_found and not error.rate_limited
    assert (error.status, error.codes) == (503, ("ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS",))


async def test_an_operation_still_running_at_its_deadline_fails_the_call(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    api, fake, _ = gce
    fake.on("DELETE", f"{INSTANCES}/a", respond(200, operation("op-3")))
    fake.on(*waits("op-3"), respond(200, operation("op-3", "RUNNING")))
    with pytest.raises(ProviderStartError, match=r"still RUNNING after 0\.2s"):
        await api.delete_instance(ZONE, "a", timeout_sec=0.2)


async def test_global_operations_are_waited_for_globally(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    api, fake, _ = gce
    fake.on("POST", f"{ROOT}/global/images", respond(200, operation("op-4", zone=None)))
    fake.on(*waits("op-4", zone=None), respond(200, operation("op-4", "DONE", zone=None)))
    await api.insert_image(
        "orbit-base",
        labels={"orbit-run-managed": "true"},
        raw_disk_url="https://storage.googleapis.com/staging/base.tar.gz",
        guest_os_features=("UEFI_COMPATIBLE", "GVNIC"),
    )
    assert fake.calls[0][3] == {
        "name": "orbit-base",
        "labels": {"orbit-run-managed": "true"},
        "rawDisk": {"source": "https://storage.googleapis.com/staging/base.tar.gz"},
        "guestOsFeatures": [{"type": "UEFI_COMPATIBLE"}, {"type": "GVNIC"}],
    }
    fake.calls.clear()
    fake.on("POST", f"{ROOT}/global/images", respond(200, operation("op-4", "DONE", zone=None)))
    await api.insert_image("orbit-task", labels={}, zone=ZONE, disk="built")
    assert fake.calls[0][3]["sourceDisk"] == f"projects/{PROJECT}/zones/{ZONE}/disks/built"
    for sources in ({}, {"zone": ZONE}, {"raw_disk_url": "u", "zone": ZONE, "disk": "d"}):
        with pytest.raises(ValueError, match="exactly one"):
            await api.insert_image("x", labels={}, **sources)


# --- retries and refusals ---


async def test_a_rate_limit_is_waited_out_and_a_refusal_is_not(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    api, fake, _ = gce
    fake.on(
        "GET",
        f"{INSTANCES}/a",
        refuse(403, "rateLimitExceeded", "Rate Limit Exceeded", **{"Retry-After": "0"}),
        refuse(429, "rateLimitExceeded", "Rate Limit Exceeded", **{"Retry-After": "0"}),
        respond(200, {"name": "a"}),
    )
    assert await api.get_instance(ZONE, "a") == {"name": "a"}
    assert len(fake.calls) == 3

    fake.calls.clear()
    fake.on("GET", f"{INSTANCES}/b", refuse(403, "forbidden", "Required 'compute.instances.get'"))
    with pytest.raises(GceError, match=r"403 forbidden: Required") as refused:
        await api.get_instance(ZONE, "b")
    assert refused.value.codes == ("forbidden",) and not refused.value.rate_limited
    assert len(fake.calls) == 1


async def test_a_rate_limit_that_outlasts_the_wait_fails_the_call(
    gce: tuple[GceApi, Fake, FixedToken], monkeypatch: pytest.MonkeyPatch
) -> None:
    api, fake, _ = gce
    monkeypatch.setattr(gce_api, "RATE_LIMIT_SEC", 0.3)
    fake.on("GET", f"{INSTANCES}/a", refuse(403, "rateLimitExceeded", **{"Retry-After": "0.1"}))
    with pytest.raises(GceError) as limited:
        await api.get_instance(ZONE, "a")
    assert limited.value.rate_limited
    assert 2 <= len(fake.calls) <= 5


async def test_an_unavailable_service_is_tried_a_few_times(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    api, fake, _ = gce
    fake.on("GET", f"{INSTANCES}/a", refuse(503, "backendError", **{"Retry-After": "0"}))
    with pytest.raises(GceError, match="503 backendError"):
        await api.get_instance(ZONE, "a")
    assert len(fake.calls) == 4


async def test_a_rejected_token_is_fetched_again_once(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    api, fake, token = gce
    fake.on(
        "GET",
        f"{INSTANCES}/a",
        refuse(401, "authError", "Invalid Credentials"),
        respond(200, {"name": "a"}),
    )
    assert await api.get_instance(ZONE, "a") == {"name": "a"}
    assert token.fetches == 2
    fake.on("GET", f"{INSTANCES}/b", refuse(401, "authError", "Invalid Credentials"))
    with pytest.raises(GceError, match="401 authError") as refused:
        await api.get_instance(ZONE, "b")
    assert token.fetches == 3
    assert TOKEN not in str(refused.value) and TOKEN not in repr(refused.value)


async def test_missing_resources_are_none_and_deleting_them_is_success(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    api, fake, _ = gce
    assert await api.get_instance(ZONE, "gone") is None
    assert await api.get_disk(ZONE, "gone") is None
    assert await api.get_image("gone") is None
    await api.delete_instance(ZONE, "gone")
    await api.delete_snapshot("gone")
    # One that goes while the delete runs, its operation failing to find it, is gone too.
    fake.on("DELETE", f"{ROOT}/zones/{ZONE}/disks/racing", respond(200, operation("op-5")))
    fake.on(
        *waits("op-5"),
        respond(
            200,
            operation(
                "op-5", "DONE", error={"errors": [{"code": "RESOURCE_NOT_FOUND", "message": "x"}]}
            ),
        ),
    )
    await api.delete_disk(ZONE, "racing")
    # Any other failure is the caller's.
    fake.on("DELETE", f"{INSTANCES}/busy", refuse(400, "resourceInUseByAnotherResource"))
    with pytest.raises(GceError, match="resourceInUseByAnotherResource"):
        await api.delete_instance(ZONE, "busy")


@pytest.mark.parametrize(
    ("status", "codes", "capacity", "not_found", "rate_limited"),
    [
        (503, ("ZONE_RESOURCE_POOL_EXHAUSTED",), True, False, False),
        (503, ("ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS",), True, False, False),
        (503, ("REGION_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS",), True, False, False),
        (503, ("POOL_CAPACITY_INSUFFICIENT",), True, False, False),
        (403, ("QUOTA_EXCEEDED",), True, False, False),
        (403, ("quotaExceeded",), True, False, False),
        (403, ("rateLimitExceeded",), False, False, True),
        (403, ("userRateLimitExceeded",), False, False, True),
        (429, ("RESOURCE_EXHAUSTED",), False, False, True),
        (404, ("notFound",), False, True, False),
        (0, ("RESOURCE_NOT_FOUND",), False, True, False),
        (400, ("UNSUPPORTED_OPERATION",), False, False, False),
    ],
)
def test_gce_errors_are_classified_by_their_codes(
    status: int, codes: tuple[str, ...], capacity: bool, not_found: bool, rate_limited: bool
) -> None:
    error = GceError(status, codes, "message")
    assert (error.capacity, error.not_found, error.rate_limited) == (
        capacity,
        not_found,
        rate_limited,
    )


# --- resources ---


async def test_instances_are_listed_by_labels_across_zones_and_pages(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    api, fake, _ = gce

    def page(request: web.Request) -> web.Response:
        if request.query.get("pageToken") == "next":
            return web.json_response(
                {"items": {"zones/us-east4-c": {"instances": [{"name": "c"}]}}}
            )
        return web.json_response(
            {
                "items": {
                    "zones/us-central1-a": {"instances": [{"name": "a"}, {"name": "b"}]},
                    "zones/europe-west4-b": {"warning": {"code": "NO_RESULTS_ON_PAGE"}},
                },
                "nextPageToken": "next",
            }
        )

    fake.on("GET", f"{ROOT}/aggregated/instances", page)
    found = await api.list_instances({"orbit-run-managed": "true", "orbit-run-retention": "keep"})
    assert [item["name"] for item in found] == ["a", "b", "c"]
    query = fake.calls[0][2]
    assert query["filter"] == (
        '(labels.orbit-run-managed = "true") (labels.orbit-run-retention = "keep")'
    )
    assert query["returnPartialSuccess"] == "true"


async def test_instance_changes_say_what_gce_expects(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    api, fake, _ = gce
    for change in (
        "setTags",
        "addAccessConfig",
        "deleteAccessConfig",
        "attachDisk",
        "setDiskAutoDelete",
    ):
        fake.on("POST", f"{INSTANCES}/vm/{change}", respond(200, operation("op", "DONE")))
    await api.set_tags(ZONE, "vm", ["orbit-egress-open"], fingerprint="fp=")
    await api.add_access_config(ZONE, "vm", access_config="egress")
    await api.delete_access_config(ZONE, "vm", access_config="egress")
    await api.attach_disk(ZONE, "vm", disk="view", device_name="volume-0", read_only=True)
    await api.set_disk_auto_delete(ZONE, "vm", device_name="boot", auto_delete=False)
    asked = {path.rsplit("/", 1)[-1]: (query, body) for _, path, query, body in fake.calls}
    assert all(query["requestId"] for query, _ in asked.values())
    assert asked["setTags"][1] == {"items": ["orbit-egress-open"], "fingerprint": "fp="}
    assert asked["addAccessConfig"][0]["networkInterface"] == "nic0"
    assert asked["addAccessConfig"][1] == {"type": "ONE_TO_ONE_NAT", "name": "egress"}
    assert asked["deleteAccessConfig"][0]["accessConfig"] == "egress"
    assert asked["attachDisk"][1] == {
        "source": f"projects/{PROJECT}/zones/{ZONE}/disks/view",
        "deviceName": "volume-0",
        "mode": "READ_ONLY",
        "autoDelete": False,
    }
    assert asked["setDiskAutoDelete"][0]["autoDelete"] == "false"


async def test_disks_are_made_from_one_image_disk_or_snapshot(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    api, fake, _ = gce
    disks = f"{ROOT}/zones/{ZONE}/disks"
    fake.on("POST", disks, respond(200, operation("op", "DONE")))
    labels = {"orbit-run-managed": "true"}
    await api.insert_disk(ZONE, "a", disk_type="pd-balanced", labels=labels, image="base")
    await api.insert_disk(ZONE, "b", disk_type="pd-balanced", labels=labels, disk="a", size_gb=80)
    await api.insert_disk(ZONE, "c", disk_type="hyperdisk-balanced", labels=labels, snapshot="s")
    bodies = [body for _, path, _, body in fake.calls if path == disks]
    assert bodies[0]["sourceImage"] == f"projects/{PROJECT}/global/images/base"
    assert bodies[0]["type"] == f"projects/{PROJECT}/zones/{ZONE}/diskTypes/pd-balanced"
    assert (bodies[1]["sourceDisk"], bodies[1]["sizeGb"]) == (api.disk_path(ZONE, "a"), "80")
    assert bodies[2]["sourceSnapshot"] == f"projects/{PROJECT}/global/snapshots/s"
    assert all(body["labels"] == labels for body in bodies)
    for sources in ({}, {"image": "base", "disk": "a"}):
        with pytest.raises(ValueError, match="exactly one"):
            await api.insert_disk(ZONE, "d", disk_type="pd-balanced", labels=labels, **sources)
    fake.on("POST", f"{ROOT}/global/snapshots", respond(200, operation("op", "DONE", zone=None)))
    await api.insert_snapshot("s", zone=ZONE, disk="a", labels=labels)
    assert fake.calls[-1][3] == {
        "name": "s",
        "sourceDisk": api.disk_path(ZONE, "a"),
        "labels": labels,
    }


async def test_serial_output_and_accelerators_are_read(
    gce: tuple[GceApi, Fake, FixedToken],
) -> None:
    api, fake, _ = gce
    fake.on(
        "GET",
        f"{INSTANCES}/vm/serialPort",
        respond(200, {"contents": "Out of memory: Killed process 42", "start": "0", "next": "31"}),
    )
    assert await api.serial_port_output(ZONE, "vm", start=0) == (
        "Out of memory: Killed process 42",
        31,
    )
    assert fake.calls[0][2] == {"port": "1", "start": "0"}

    def page(request: web.Request) -> web.Response:
        if request.query.get("pageToken"):
            return web.json_response({"items": [{"name": "nvidia-l4-vws"}]})
        return web.json_response({"items": [{"name": "nvidia-l4"}], "nextPageToken": "2"})

    fake.on("GET", f"{ROOT}/zones/{ZONE}/acceleratorTypes", page)
    assert await api.accelerator_types(ZONE) == ("nvidia-l4", "nvidia-l4-vws")


# --- names ---


def test_labels_and_names_are_what_gce_accepts() -> None:
    assert label_value("agentslastexam.Excel-Pivot/v2") == "agentslastexam-excel-pivot-v2"
    assert label_value("keep") == "keep" and label_value("under_score") == "under_score"
    long_id = "agentslastexam.render-a-very-long-scene-name-20261129T040506Z-" + "f" * 6
    assert len(label_value(long_id * 2)) == 63
    name = resource_name(f"{long_id}-solver-abc123")
    assert len(name) <= 63 and name.startswith("orbit-") and name.endswith("abc123")
    assert resource_name("Task.One--x-") == "orbit-task-one-x"
    for text in ("A", "x" * 200, "--", "9lives"):
        made = resource_name(text)
        assert len(made) <= 63 and made[0].isalpha() and made[-1].isalnum()
        assert set(made) <= set("abcdefghijklmnopqrstuvwxyz0123456789-")


def test_the_tail_of_a_programs_errors_is_its_last_lines() -> None:
    text = "one\n\ntwo\nthree\nfour\nfive\nsix\n"
    assert stderr_tail(text) == "two\nthree\nfour\nfive\nsix"
    assert stderr_tail(text, 2) == "five\nsix"


# --- the access token ---


def _fake_gcloud(directory: Path, script: str) -> Path:
    """A ``gcloud`` on ``PATH`` that runs ``script`` with its arguments in ``argv``."""
    directory.mkdir(parents=True, exist_ok=True)
    program = directory / "gcloud"
    program.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n{script}\n")
    program.chmod(0o755)
    return program


async def test_the_token_comes_from_gcloud_with_its_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = tmp_path / "calls"
    expiry = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3000))
    script = """
calls = CALLS
with open(calls, "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
count = len(open(calls).read().splitlines())
print(json.dumps({"credential": {"access_token": f"tok-{count}", "token_expiry": EXPIRY}}))
"""
    _fake_gcloud(
        tmp_path / "bin", script.replace("CALLS", repr(str(calls))).replace("EXPIRY", repr(expiry))
    )
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    token = GcloudToken()
    assert await token.get() == "tok-1"
    assert await token.get() == "tok-1"  # cached while it is valid
    assert calls.read_text().split("\n")[0] == (
        "config config-helper --format=json --min-expiry=600s"
    )
    token.discard()
    assert await token.get() == "tok-2"
    # One that expires within the renewal margin is fetched again before it is used.
    monkeypatch.setattr(gce_api, "_TOKEN_RENEW_BEFORE_SEC", 3600)
    token.discard()
    assert await token.get() == "tok-3"
    assert await token.get() == "tok-4"


async def test_without_gcloud_or_a_sign_in_there_is_no_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    with pytest.raises(ConfigError, match="not installed"):
        await GcloudToken().get()
    _fake_gcloud(
        tmp_path / "bin",
        "sys.stderr.write('ERROR: (gcloud.config.config-helper) You do not currently have an "
        "active account selected.\\n'); sys.exit(1)",
    )
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    with pytest.raises(ConfigError, match=r"gcloud auth login.*active account selected"):
        await GcloudToken().get()
