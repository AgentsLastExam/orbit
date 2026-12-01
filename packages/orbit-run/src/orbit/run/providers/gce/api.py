"""The part of Compute Engine's REST API (v1) the GCE Provider uses.

Everything here is Host-side. Every call carries an OAuth access token of gcloud's active
account, the identity the IAP tunnels use too, so one sign-in serves both and no key is
ever a setting. Every call that changes something carries a ``requestId``, which GCE
honours for an hour, so a call retried after a lost reply is never done twice. Calls are
retried only where GCE says "later": a rate limit for up to ``RATE_LIMIT_SEC``, and an
unavailable service or a lost connection a few times; a refusal reaches the caller as what
it is.

A change returns an operation; each method here waits for it, and an operation that ends
in an error raises with GCE's error codes.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import aiohttp

from orbit.core.errors import ConfigError, ProviderStartError
from orbit.run.process import run

__all__ = [
    "API_URL",
    "EPISODE_LABEL",
    "GCLOUD",
    "MANAGED_LABEL",
    "RATE_LIMIT_SEC",
    "RETENTION_LABEL",
    "ROLE_LABEL",
    "GceApi",
    "GceError",
    "GcloudToken",
    "label_value",
    "last_segment",
    "resource_name",
    "stderr_tail",
]

API_URL = "https://compute.googleapis.com/compute/v1"
#: The Google Cloud CLI, which signs in, gives access tokens and runs IAP tunnels.
GCLOUD = "gcloud"

#: GCE labels hold lowercase letters, digits, ``_`` and ``-``, so Orbit's own, under which
#: listing and destroying act, are prefixed ``orbit-run-`` rather than Daytona's ``orbit.run.``.
MANAGED_LABEL = "orbit-run-managed"
EPISODE_LABEL = "orbit-run-episode"
ROLE_LABEL = "orbit-run-role"
RETENTION_LABEL = "orbit-run-retention"

#: How long a call keeps waiting out GCE's rate limit before it fails.
RATE_LIMIT_SEC = 300.0
_RETRY_STATUSES = frozenset({500, 502, 503, 504})
_ATTEMPTS = 4
#: ``operations.wait`` answers once the operation is done or after about two minutes.
_WAIT_CALL_TIMEOUT_SEC = 150.0
_GCLOUD_TIMEOUT_SEC = 60.0
#: A token is fetched valid for at least this long, and fetched again this long before it
#: expires.
_TOKEN_MIN_LIFE_SEC = 600
_TOKEN_RENEW_BEFORE_SEC = 300

_CAPACITY_CODES = frozenset(
    {
        "ZONE_RESOURCE_POOL_EXHAUSTED",
        "ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS",
        "REGION_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS",
        "POOL_CAPACITY_INSUFFICIENT",
        "QUOTA_EXCEEDED",
        "quotaExceeded",
    }
)
_NOT_FOUND_CODES = frozenset({"notFound", "RESOURCE_NOT_FOUND"})
_EXISTS_CODES = frozenset({"alreadyExists", "RESOURCE_ALREADY_EXISTS"})
_RATE_LIMIT_CODES = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})
_NAME_LIMIT = 63


class GceError(ProviderStartError):
    """GCE refused a call, or an operation it accepted ended in an error."""

    def __init__(
        self,
        status: int,
        codes: Sequence[str],
        message: str,
        *,
        retry_after: float | None = None,
    ) -> None:
        named = f" {', '.join(codes)}" if codes else ""
        super().__init__(f"GCE {status or 'transport'}{named}: {message}")
        self.status = status
        """The HTTP status, or 0 when no answer came."""
        self.codes = tuple(codes)
        """GCE's error codes: the ``reason`` of each error of an answer, such as
        ``notFound``, or of a failed operation its ``code``, such as
        ``ZONE_RESOURCE_POOL_EXHAUSTED``."""
        self.reason = message
        self.retry_after = retry_after
        """Seconds GCE asked the caller to wait, when it said."""

    @property
    def capacity(self) -> bool:
        """GCE has no room for it now in this zone or region, or the project's quota has none:
        another zone may."""
        return bool(_CAPACITY_CODES.intersection(self.codes))

    @property
    def not_found(self) -> bool:
        return self.status == 404 or bool(_NOT_FOUND_CODES.intersection(self.codes))

    @property
    def already_exists(self) -> bool:
        """A resource of that name exists, as one another Host is making may."""
        return bool(_EXISTS_CODES.intersection(self.codes))

    @property
    def rate_limited(self) -> bool:
        """GCE limited the project's rate of calls; the same call succeeds later."""
        return self.status == 429 or bool(_RATE_LIMIT_CODES.intersection(self.codes))


class GcloudToken:
    """An OAuth access token of gcloud's active account. ``gcloud config config-helper``
    gives it with its expiry, which ``gcloud auth print-access-token`` does not, so it is
    fetched again before it expires rather than after a call fails."""

    def __init__(self) -> None:
        self._token: str | None = None
        self._renew_at = 0.0
        self._lock = asyncio.Lock()

    async def get(self) -> str:
        async with self._lock:
            if self._token is None or time.time() >= self._renew_at:
                self._token, self._renew_at = await _fetch_token()
            return self._token

    def discard(self) -> None:
        """Forget the token, as GCE no longer accepts it."""
        self._token = None


class GceApi:
    """A thin asynchronous client for one project."""

    def __init__(
        self, project: str, *, token: GcloudToken | None = None, base_url: str = API_URL
    ) -> None:
        self.project = project
        self._token = token or GcloudToken()
        self._base = f"{base_url.rstrip('/')}/projects/{project}"

    # --- transport -------------------------------------------------------------

    async def request(
        self,
        method: str,
        path: str,
        *,
        body: object | None = None,
        params: Mapping[str, str] | None = None,
        timeout_sec: float = 60,
    ) -> Any:
        """One call, below the project, retried while GCE says to try again. Returns the
        decoded body."""
        return await self.call(
            method, f"{self._base}{path}", body=body, params=params, timeout_sec=timeout_sec
        )

    async def call(
        self,
        method: str,
        url: str,
        *,
        body: object | None = None,
        params: Mapping[str, str] | None = None,
        timeout_sec: float = 60,
    ) -> Any:
        """One call to ``url``, of any Google Cloud API that takes the same token and
        answers errors as Compute Engine does, such as Cloud DNS's or Cloud Storage's,
        retried as :meth:`request` is."""
        loop = asyncio.get_running_loop()
        rate_deadline = loop.time() + RATE_LIMIT_SEC
        failures = waits = 0
        signed_again = False
        while True:
            token = await self._token.get()
            try:
                # A session per call: nothing to close, and the Provider contract has no
                # lifecycle hook to close one with.
                async with (
                    aiohttp.ClientSession() as session,
                    session.request(
                        method,
                        url,
                        json=body,
                        params=params,
                        headers={"Authorization": f"Bearer {token}"},
                        timeout=aiohttp.ClientTimeout(total=timeout_sec),
                    ) as response,
                ):
                    text = await response.text()
                    if response.status < 300:
                        return json.loads(text) if text.strip() else None
                    error = _answer_error(
                        response.status, text, _seconds(response.headers.get("Retry-After"))
                    )
            except (aiohttp.ClientError, TimeoutError) as exc:
                error = GceError(0, (), f"{type(exc).__name__}: {exc}")
            if error.status == 401 and not signed_again:
                self._token.discard()
                signed_again = True
                continue
            if error.rate_limited:
                remaining = rate_deadline - loop.time()
                if remaining <= 0:
                    raise error
                waits += 1
                delay = error.retry_after if error.retry_after is not None else 2.0**waits
                await asyncio.sleep(min(max(delay, 0.5), 30.0, remaining))
                continue
            failures += 1
            if (error.status and error.status not in _RETRY_STATUSES) or failures >= _ATTEMPTS:
                raise error
            delay = error.retry_after if error.retry_after is not None else 2.0**failures
            await asyncio.sleep(min(delay, 30.0))

    async def _change(
        self,
        method: str,
        path: str,
        *,
        body: object | None = None,
        params: Mapping[str, str] | None = None,
        timeout_sec: float,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """A call that changes something, and its operation once that is done."""
        identified = {**(params or {}), "requestId": request_id or str(uuid.uuid4())}
        operation = await self.request(method, path, body=body, params=identified)
        return await self.wait(operation, timeout_sec=timeout_sec)

    async def wait(self, operation: dict[str, Any], *, timeout_sec: float) -> dict[str, Any]:
        """``operation`` once it is done; raises :class:`GceError` with GCE's codes when it
        ended in an error."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_sec
        if operation.get("zone"):
            scope = f"/zones/{last_segment(operation['zone'])}"
        elif operation.get("region"):
            scope = f"/regions/{last_segment(operation['region'])}"
        else:
            scope = "/global"
        while operation.get("status") != "DONE":
            if loop.time() >= deadline:
                raise ProviderStartError(
                    f"GCE {operation.get('operationType')} of "
                    f"{last_segment(operation.get('targetLink', '?'))} was still "
                    f"{operation.get('status')} after {timeout_sec:g}s"
                )
            operation = await self.request(
                "POST",
                f"{scope}/operations/{operation['name']}/wait",
                timeout_sec=_WAIT_CALL_TIMEOUT_SEC,
            )
        if error := operation.get("error"):
            errors = error.get("errors") or [{}]
            raise GceError(
                int(operation.get("httpErrorStatusCode") or 0),
                [str(entry.get("code", "")) for entry in errors if entry.get("code")],
                "; ".join(str(entry.get("message", "")) for entry in errors)
                or str(operation.get("httpErrorMessage") or "the operation failed"),
            )
        return operation

    async def _get(self, path: str) -> dict[str, Any] | None:
        """The resource, or ``None`` once it is gone."""
        try:
            return await self.request("GET", path)
        except GceError as exc:
            if exc.not_found:
                return None
            raise

    async def _delete(self, path: str, *, timeout_sec: float) -> None:
        """Idempotent: a resource that is already gone, or goes while this waits, is
        success."""
        try:
            await self._change("DELETE", path, timeout_sec=timeout_sec)
        except GceError as exc:
            if not exc.not_found:
                raise

    async def _list(self, path: str, labels: Mapping[str, str]) -> list[dict[str, Any]]:
        """Every resource carrying all of ``labels``, across pages and, for an aggregated
        list, across zones."""
        found: list[dict[str, Any]] = []
        params = {"filter": _label_filter(labels), "maxResults": "500"}
        if path.startswith("/aggregated/"):
            params["returnPartialSuccess"] = "true"
        while True:
            page = await self.request("GET", path, params=params) or {}
            items = page.get("items") or []
            if isinstance(items, dict):  # an aggregated list, by zone
                kind = path.rsplit("/", 1)[-1]
                items = [item for scope in items.values() for item in scope.get(kind) or []]
            found.extend(items)
            if not page.get("nextPageToken"):
                return found
            params["pageToken"] = page["nextPageToken"]

    # --- the project -----------------------------------------------------------

    async def get_project(self) -> dict[str, Any]:
        """The project, which answers once its Compute Engine API is enabled and gcloud's
        account may read it."""
        return await self.request("GET", "")

    # --- instances -------------------------------------------------------------

    async def insert_instance(
        self,
        zone: str,
        body: dict[str, Any],
        *,
        request_id: str | None = None,
        timeout_sec: float = 600,
    ) -> dict[str, Any]:
        """Create an instance and wait until GCE has. A caller that repeats a create whose
        outcome it did not learn passes the first one's ``request_id``, so that GCE makes
        one instance."""
        return await self._change(
            "POST",
            f"/zones/{zone}/instances",
            body=body,
            timeout_sec=timeout_sec,
            request_id=request_id,
        )

    async def get_instance(self, zone: str, name: str) -> dict[str, Any] | None:
        return await self._get(f"/zones/{zone}/instances/{name}")

    async def delete_instance(
        self, zone: str, name: str, *, timeout_sec: float = 600, wait: bool = True
    ) -> None:
        """Delete it; without ``wait``, once GCE has begun to, which it finishes whatever
        becomes of the caller: shutting the guest down first, it takes up to a minute or
        more."""
        path = f"/zones/{zone}/instances/{name}"
        if wait:
            await self._delete(path, timeout_sec=timeout_sec)
            return
        try:
            await self.request("DELETE", path, params={"requestId": str(uuid.uuid4())})
        except GceError as exc:
            if not exc.not_found:
                raise

    async def set_instance_labels(
        self, zone: str, name: str, labels: Mapping[str, str], *, fingerprint: str
    ) -> None:
        """Replace the instance's labels. ``fingerprint`` is its ``labelFingerprint`` as read;
        GCE refuses the change (412) once another changed them since."""
        await self._change(
            "POST",
            f"/zones/{zone}/instances/{name}/setLabels",
            body={"labels": dict(labels), "labelFingerprint": fingerprint},
            timeout_sec=120,
        )

    async def list_instances(self, labels: Mapping[str, str]) -> list[dict[str, Any]]:
        """Every instance of the project carrying all of ``labels``, in every zone."""
        return await self._list("/aggregated/instances", labels)

    async def set_tags(
        self, zone: str, name: str, tags: Sequence[str], *, fingerprint: str
    ) -> None:
        """Replace its network tags. ``fingerprint`` is the one the instance had when its
        tags were read; GCE refuses the change (412) once another changed them since."""
        await self._change(
            "POST",
            f"/zones/{zone}/instances/{name}/setTags",
            body={"items": list(tags), "fingerprint": fingerprint},
            timeout_sec=120,
        )

    async def add_access_config(
        self, zone: str, name: str, *, access_config: str, network_interface: str = "nic0"
    ) -> None:
        """Give the interface an external address, which its traffic leaves the VPC by."""
        await self._change(
            "POST",
            f"/zones/{zone}/instances/{name}/addAccessConfig",
            params={"networkInterface": network_interface},
            body={"type": "ONE_TO_ONE_NAT", "name": access_config},
            timeout_sec=120,
        )

    async def delete_access_config(
        self, zone: str, name: str, *, access_config: str, network_interface: str = "nic0"
    ) -> None:
        """Take the interface's external address away."""
        await self._change(
            "POST",
            f"/zones/{zone}/instances/{name}/deleteAccessConfig",
            params={"networkInterface": network_interface, "accessConfig": access_config},
            timeout_sec=120,
        )

    async def attach_disk(
        self,
        zone: str,
        name: str,
        *,
        disk: str,
        device_name: str,
        read_only: bool = False,
    ) -> None:
        """Attach ``disk``, a disk of the same zone, which outlives the instance."""
        await self._change(
            "POST",
            f"/zones/{zone}/instances/{name}/attachDisk",
            body={
                "source": self.disk_path(zone, disk),
                "deviceName": device_name,
                "mode": "READ_ONLY" if read_only else "READ_WRITE",
                "autoDelete": False,
            },
            timeout_sec=300,
        )

    async def set_disk_auto_delete(
        self, zone: str, name: str, *, device_name: str, auto_delete: bool
    ) -> None:
        """Whether deleting the instance deletes the attached disk too."""
        await self._change(
            "POST",
            f"/zones/{zone}/instances/{name}/setDiskAutoDelete",
            params={"deviceName": device_name, "autoDelete": str(auto_delete).lower()},
            timeout_sec=120,
        )

    async def serial_port_output(
        self, zone: str, name: str, *, port: int = 1, start: int = 0
    ) -> tuple[str, int]:
        """What the guest wrote to a serial port from byte ``start`` on, and the offset to
        read from next. GCE keeps the last 1 MiB of each port; an older ``start`` reads from
        the oldest byte it kept."""
        data = await self.request(
            "GET",
            f"/zones/{zone}/instances/{name}/serialPort",
            params={"port": str(port), "start": str(start)},
        )
        return str(data.get("contents") or ""), int(data.get("next") or start)

    # --- disks -----------------------------------------------------------------

    def disk_path(self, zone: str, name: str) -> str:
        """The disk's resource path, which instances, images and snapshots name it by."""
        return f"projects/{self.project}/zones/{zone}/disks/{name}"

    async def insert_disk(
        self,
        zone: str,
        name: str,
        *,
        disk_type: str,
        labels: Mapping[str, str],
        image: str | None = None,
        disk: str | None = None,
        snapshot: str | None = None,
        size_gb: int | None = None,
        timeout_sec: float = 900,
    ) -> None:
        """Create a disk of ``disk_type``, such as ``pd-balanced``, from one of the project's
        images, a clone of a disk of the same zone, or one of its snapshots, at least as large
        as its source."""
        sources = {
            "sourceImage": image and f"projects/{self.project}/global/images/{image}",
            "sourceDisk": disk and self.disk_path(zone, disk),
            "sourceSnapshot": snapshot and f"projects/{self.project}/global/snapshots/{snapshot}",
        }
        named = {key: value for key, value in sources.items() if value}
        if len(named) != 1:
            raise ValueError("a disk is made from exactly one image, disk or snapshot")
        body: dict[str, Any] = {
            "name": name,
            "type": f"projects/{self.project}/zones/{zone}/diskTypes/{disk_type}",
            "labels": dict(labels),
            **named,
        }
        if size_gb is not None:
            body["sizeGb"] = str(size_gb)
        await self._change("POST", f"/zones/{zone}/disks", body=body, timeout_sec=timeout_sec)

    async def get_disk(self, zone: str, name: str) -> dict[str, Any] | None:
        return await self._get(f"/zones/{zone}/disks/{name}")

    async def delete_disk(self, zone: str, name: str, *, timeout_sec: float = 600) -> None:
        await self._delete(f"/zones/{zone}/disks/{name}", timeout_sec=timeout_sec)

    async def set_disk_labels(
        self, zone: str, name: str, labels: Mapping[str, str], *, fingerprint: str
    ) -> None:
        """Replace the disk's labels. ``fingerprint`` is its ``labelFingerprint`` as read;
        GCE refuses the change (412) once another changed them since."""
        await self._change(
            "POST",
            f"/zones/{zone}/disks/{name}/setLabels",
            body={"labels": dict(labels), "labelFingerprint": fingerprint},
            timeout_sec=120,
        )

    # --- snapshots -------------------------------------------------------------

    async def insert_snapshot(
        self,
        name: str,
        *,
        zone: str,
        disk: str,
        labels: Mapping[str, str],
        timeout_sec: float = 1800,
    ) -> None:
        """Save a standard snapshot of ``disk``, which outlives it and restores in any zone."""
        await self._change(
            "POST",
            "/global/snapshots",
            body={"name": name, "sourceDisk": self.disk_path(zone, disk), "labels": dict(labels)},
            timeout_sec=timeout_sec,
        )

    async def get_snapshot(self, name: str) -> dict[str, Any] | None:
        return await self._get(f"/global/snapshots/{name}")

    async def delete_snapshot(self, name: str, *, timeout_sec: float = 600) -> None:
        await self._delete(f"/global/snapshots/{name}", timeout_sec=timeout_sec)

    # --- images ----------------------------------------------------------------

    async def insert_image(
        self,
        name: str,
        *,
        labels: Mapping[str, str],
        raw_disk_url: str | None = None,
        zone: str | None = None,
        disk: str | None = None,
        guest_os_features: Sequence[str] = (),
        description: str = "",
        timeout_sec: float = 3600,
    ) -> None:
        """Create an image from a raw disk archive in Cloud Storage
        (``https://storage.googleapis.com/<bucket>/<object>``), or from a disk of ``zone``.
        ``guest_os_features`` are GCE's, such as ``UEFI_COMPATIBLE`` and ``GVNIC``;
        ``description`` says what it was made from."""
        body: dict[str, Any] = {"name": name, "labels": dict(labels)}
        if description:
            body["description"] = description
        if (raw_disk_url is None) == (disk is None) or (disk is None) != (zone is None):
            raise ValueError("an image is made from exactly one raw disk archive or zone's disk")
        if raw_disk_url is not None:
            body["rawDisk"] = {"source": raw_disk_url}
        else:
            assert zone is not None and disk is not None
            body["sourceDisk"] = self.disk_path(zone, disk)
        if guest_os_features:
            body["guestOsFeatures"] = [{"type": feature} for feature in guest_os_features]
        await self._change("POST", "/global/images", body=body, timeout_sec=timeout_sec)

    async def get_image(self, name: str) -> dict[str, Any] | None:
        return await self._get(f"/global/images/{name}")

    async def delete_image(self, name: str, *, timeout_sec: float = 600) -> None:
        await self._delete(f"/global/images/{name}", timeout_sec=timeout_sec)

    # --- the network -----------------------------------------------------------

    async def get_network(self, name: str) -> dict[str, Any] | None:
        return await self._get(f"/global/networks/{name}")

    async def insert_network(self, body: Mapping[str, Any]) -> None:
        await self._change("POST", "/global/networks", body=dict(body), timeout_sec=600)

    async def subnetworks(self, network: str) -> list[dict[str, Any]]:
        """Every subnetwork of the network ``network``, in every region."""
        found: list[dict[str, Any]] = []
        params = {"maxResults": "500", "returnPartialSuccess": "true"}
        while True:
            page = await self.request("GET", "/aggregated/subnetworks", params=params) or {}
            for scope in (page.get("items") or {}).values():
                found.extend(
                    subnetwork
                    for subnetwork in scope.get("subnetworks") or ()
                    if str(subnetwork.get("network", "")).endswith(f"/global/networks/{network}")
                )
            if not page.get("nextPageToken"):
                return found
            params["pageToken"] = page["nextPageToken"]

    async def insert_subnetwork(self, region: str, body: Mapping[str, Any]) -> None:
        await self._change(
            "POST", f"/regions/{region}/subnetworks", body=dict(body), timeout_sec=600
        )

    async def get_firewall(self, name: str) -> dict[str, Any] | None:
        return await self._get(f"/global/firewalls/{name}")

    async def insert_firewall(self, body: Mapping[str, Any]) -> None:
        await self._change("POST", "/global/firewalls", body=dict(body), timeout_sec=600)

    # --- zones -----------------------------------------------------------------

    async def accelerator_types(self, zone: str) -> tuple[str, ...]:
        """The names of the accelerator types ``zone`` offers, such as ``nvidia-l4``."""
        names: list[str] = []
        params: dict[str, str] = {"maxResults": "500"}
        while True:
            page = await self.request("GET", f"/zones/{zone}/acceleratorTypes", params=params)
            names.extend(str(item["name"]) for item in (page or {}).get("items") or [])
            if not (page or {}).get("nextPageToken"):
                return tuple(names)
            params["pageToken"] = page["nextPageToken"]


def label_value(text: str) -> str:
    """``text`` as a GCE label value: at most 63 lowercase letters, digits, ``_`` and ``-``."""
    return _fit(re.sub(r"[^a-z0-9_-]+", "-", text.lower()))


def resource_name(text: str) -> str:
    """``text``, such as a sandbox id, as a GCE resource name, unique as ``text`` is: at most
    63 lowercase letters, digits and hyphens, beginning ``orbit-`` and ending in a letter or
    digit. A longer one drops its middle, as an id ends in its random part."""
    return _fit("orbit-" + re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")).strip("-")


def stderr_tail(text: str, lines: int = 5) -> str:
    """The last non-empty lines of a program's error output, which say why it failed."""
    return "\n".join([line for line in text.splitlines() if line.strip()][-lines:])


def _fit(text: str) -> str:
    if len(text) <= _NAME_LIMIT:
        return text
    half = (_NAME_LIMIT - 1) // 2
    return f"{text[:half]}-{text[-half:]}"


def _label_filter(labels: Mapping[str, str]) -> str:
    """A list filter every one of ``labels`` must match: GCE ANDs parenthesised terms."""
    return " ".join(f'(labels.{key} = "{value}")' for key, value in labels.items())


def _answer_error(status: int, text: str, retry_after: float | None) -> GceError:
    """GCE's error answer, ``{"error": {"code", "message", "errors": [{"reason"}]}}``."""
    try:
        error = json.loads(text).get("error") or {}
    except (ValueError, AttributeError):
        return GceError(status, (), text.strip()[:300], retry_after=retry_after)
    if not isinstance(error, dict):
        return GceError(status, (), str(error)[:300], retry_after=retry_after)
    codes = [str(entry["reason"]) for entry in error.get("errors") or [] if entry.get("reason")]
    if not codes and error.get("status"):
        codes = [str(error["status"])]
    message = str(error.get("message") or text.strip())[:500]
    return GceError(status, codes, message, retry_after=retry_after)


def _seconds(header: str | None) -> float | None:
    """A ``Retry-After`` given in seconds; any other form leaves the caller's backoff."""
    try:
        return max(0.0, float(header)) if header else None
    except ValueError:
        return None


def last_segment(url: str) -> str:
    """The last segment of a resource's URL or partial path: its name."""
    return url.rstrip("/").rsplit("/", 1)[-1]


async def _fetch_token() -> tuple[str, float]:
    """An access token valid for at least ``_TOKEN_MIN_LIFE_SEC``, and when to fetch the
    next one."""
    try:
        code, stdout, stderr = await run(
            GCLOUD,
            "config",
            "config-helper",
            "--format=json",
            f"--min-expiry={_TOKEN_MIN_LIFE_SEC}s",
            timeout=_GCLOUD_TIMEOUT_SEC,
        )
    except FileNotFoundError:
        raise ConfigError(
            "the GCE Provider signs in through gcloud, which is not installed; install the "
            "Google Cloud CLI and run `gcloud auth login`"
        ) from None
    if code != 0:
        raise ConfigError(
            f"gcloud gave no access token (run `gcloud auth login`): {stderr_tail(stderr)}"
        )
    try:
        credential = json.loads(stdout)["credential"]
        token = str(credential["access_token"])
    except (ValueError, KeyError, TypeError):
        raise ConfigError("gcloud config config-helper gave no access token") from None
    expiry = str(credential.get("token_expiry") or "")
    try:
        expires = datetime.strptime(expiry, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except ValueError:
        # Some credential types state no expiry; GCE's 401 then asks for another token.
        expires = time.time() + _TOKEN_MIN_LIFE_SEC
    return token, expires - _TOKEN_RENEW_BEFORE_SEC
