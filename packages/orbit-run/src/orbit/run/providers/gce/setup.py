"""What ``orbit gce setup`` makes in a project once, and the Provider's preflight checks.

Every GCE Sandbox lives in a VPC network of Orbit's own, ``sandbox.gce.vpc_network``, which
holds the rules that confine it, where the agent cannot reach them:

- the network, with custom subnetworks and an MTU of 1500 rather than GCE's default of 1460,
  the 1500 Orbit's bases keep: Google's own images take the network's MTU through the guest
  environment the bases leave out, and a guest's packets larger than its network's MTU are
  lost. A subnetwork ``<network>-<region>`` for each region of ``sandbox.gce.zones``, each a
  /20 of ``SUBNET_BLOCK`` no other of the network overlaps, without Private Google Access,
  so a sealed guest reaches no Google API either;
- ``<network>-allow-iap-guestd``: guestd's port, from IAP's range alone, to every Sandbox
  (``SANDBOX_TAG``); nothing else may connect to one, another Sandbox included;
- ``<network>-deny-egress``: no Sandbox sends anything out (priority 1000);
- ``<network>-allow-egress-open``: but one with ``OPEN_TAG`` (priority 900), which also
  needs an external address to leave by;
- ``<network>-no-metadata-dns``: a DNS server policy that forwards every query the
  metadata server takes to ``UNUSED_RESOLVER``, which answers none. No firewall rule
  stops a guest asking the metadata server, so without it a sealed guest would still
  resolve names, and could carry data out in them;
- ``sandbox.gce.image_staging_bucket``, when set: the Cloud Storage bucket VM disks are
  uploaded to on their way into images, with uniform access and public access prevented.

Everything is made through the REST APIs of Compute Engine, Cloud DNS and Cloud Storage with
gcloud's token, as the Provider calls Compute Engine: their answers are structured, so an
existing resource is told from a refusal without parsing a CLI's messages, and the calls
are retried as every other is. What exists is left as it is; a resource of Orbit's name
that differs from what Orbit makes is reported, never changed.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from orbit.core.config import GceProviderConfig
from orbit.core.errors import ConfigError
from orbit.run import guestd
from orbit.run.providers.gce.api import MANAGED_LABEL, GceApi, GceError, last_segment

__all__ = [
    "IAP_RANGE",
    "OPEN_TAG",
    "SANDBOX_TAG",
    "SUBNET_BLOCK",
    "UNUSED_RESOLVER",
    "firewalls",
    "missing_setup",
    "regions",
    "set_up",
    "subnet_name",
    "zone_region",
]

#: Every Sandbox's network tag.
SANDBOX_TAG = "orbit-sandbox"
#: The tag of a Sandbox whose egress is open.
OPEN_TAG = "orbit-egress-open"
#: Where IAP's TCP forwarding connects from.
IAP_RANGE = "35.235.240.0/20"
#: The private block the network's subnetworks are cut from, a /20 each; its last /20 is
#: never cut, and holds ``UNUSED_RESOLVER``.
SUBNET_BLOCK = ipaddress.ip_network("10.80.0.0/12")
SUBNET_PREFIX = 20
UNUSED_RESOLVER = "10.95.255.254"
DNS_URL = "https://dns.googleapis.com/dns/v1"
STORAGE_URL = "https://storage.googleapis.com/storage/v1"
MTU = 1500


def zone_region(zone: str) -> str:
    """The region ``zone`` is in."""
    return zone.rsplit("-", 1)[0]


def regions(config: GceProviderConfig) -> list[str]:
    """The regions of the configured zones, in their order."""
    return list(dict.fromkeys(zone_region(zone) for zone in config.zones))


def subnet_name(network: str, region: str) -> str:
    """The subnetwork of ``network`` that a Sandbox in ``region`` is attached to."""
    return f"{network}-{region}"


def dns_policy_name(network: str) -> str:
    return f"{network}-no-metadata-dns"


def firewalls(network: str) -> list[dict[str, Any]]:
    """The network's firewall rules, as Compute Engine takes them."""
    tagged = {"network": f"global/networks/{network}"}
    return [
        {
            "name": f"{network}-allow-iap-guestd",
            "description": "Orbit: guestd's port, from IAP alone, to every Sandbox",
            **tagged,
            "direction": "INGRESS",
            "priority": 1000,
            "sourceRanges": [IAP_RANGE],
            "targetTags": [SANDBOX_TAG],
            "allowed": [{"IPProtocol": "tcp", "ports": [str(guestd.PORT)]}],
        },
        {
            "name": f"{network}-deny-egress",
            "description": "Orbit: no Sandbox sends anything out",
            **tagged,
            "direction": "EGRESS",
            "priority": 1000,
            "destinationRanges": ["0.0.0.0/0"],
            "targetTags": [SANDBOX_TAG],
            "denied": [{"IPProtocol": "all"}],
        },
        {
            "name": f"{network}-allow-egress-open",
            "description": "Orbit: but one whose egress is open",
            **tagged,
            "direction": "EGRESS",
            "priority": 900,
            "destinationRanges": ["0.0.0.0/0"],
            "targetTags": [OPEN_TAG],
            "allowed": [{"IPProtocol": "all"}],
        },
    ]


def _network_url(project: str, network: str) -> str:
    return f"https://www.googleapis.com/compute/v1/projects/{project}/global/networks/{network}"


def _is_network(url: object, network: str) -> bool:
    """Whether ``url``, a network's URL or partial path, names ``network``."""
    return str(url or "").rsplit("global/networks/", 1)[-1] == network


async def missing_setup(api: GceApi, config: GceProviderConfig) -> list[str]:
    """What of the setup is missing, or differs from what ``orbit gce setup`` makes; empty
    when it is all there."""
    network = config.vpc_network
    found = await api.get_network(network)
    if found is None:
        return [f"the network {network}"]
    problems = _network_differs(found)
    subnetworks = {str(item.get("name")) for item in await api.subnetworks(network)}
    problems += [
        f"the subnetwork {subnet_name(network, region)}"
        for region in regions(config)
        if subnet_name(network, region) not in subnetworks
    ]
    for wanted in firewalls(network):
        rule = await api.get_firewall(wanted["name"])
        if rule is None:
            problems.append(f"the firewall rule {wanted['name']}")
        elif why := _firewall_differs(rule, wanted):
            problems.append(f"the firewall rule {wanted['name']} {why}")
    policy = await _get(
        api, f"{DNS_URL}/projects/{api.project}/policies/{dns_policy_name(network)}"
    )
    if policy is None:
        problems.append(f"the DNS policy {dns_policy_name(network)}")
    elif why := _policy_differs(policy, network):
        problems.append(f"the DNS policy {dns_policy_name(network)} {why}")
    if bucket_name := config.image_staging_bucket:
        bucket = await _get(api, f"{STORAGE_URL}/b/{bucket_name}")
        if bucket is None:
            problems.append(f"the bucket {bucket_name}")
        elif why := _bucket_differs(bucket):
            problems.append(f"the bucket {bucket_name} {why}")
    return problems


async def set_up(
    api: GceApi, config: GceProviderConfig, *, said: Callable[[str], None] = lambda line: None
) -> None:
    """Make what is missing of the setup, saying what it made and what it found through
    ``said``. Raises :class:`ConfigError` naming what exists but differs, which it leaves as
    it is."""
    network = config.vpc_network
    differs: list[str] = []
    found = await api.get_network(network)
    if found is None:
        await api.insert_network(
            {
                "name": network,
                "description": "Orbit's GCE Sandboxes",
                "autoCreateSubnetworks": False,
                "mtu": MTU,
                "routingConfig": {"routingMode": "REGIONAL"},
            }
        )
        said(f"made the network {network}")
    else:
        differs += [f"the network {network} {why}" for why in _network_differs(found)]
        said(f"the network {network} exists")
    subnetworks = await api.subnetworks(network)
    names = {str(item.get("name")) for item in subnetworks}
    taken = [_ranges(item) for item in subnetworks]
    used = [network_range for ranges in taken for network_range in ranges]
    for region in regions(config):
        name = subnet_name(network, region)
        if name in names:
            said(f"the subnetwork {name} exists")
            continue
        cidr = _free_range(used)
        await api.insert_subnetwork(
            region,
            {
                "name": name,
                "network": f"global/networks/{network}",
                "ipCidrRange": str(cidr),
                "privateIpGoogleAccess": False,
                "description": "Orbit's GCE Sandboxes in this region",
            },
        )
        used.append(cidr)
        said(f"made the subnetwork {name} ({cidr})")
    for wanted in firewalls(network):
        rule = await api.get_firewall(wanted["name"])
        if rule is None:
            await api.insert_firewall(wanted)
            said(f"made the firewall rule {wanted['name']}")
        elif why := _firewall_differs(rule, wanted):
            differs.append(f"the firewall rule {wanted['name']} {why}")
        else:
            said(f"the firewall rule {wanted['name']} exists")
    await _set_up_dns(api, network, said, differs)
    if bucket_name := config.image_staging_bucket:
        await _set_up_bucket(api, config, bucket_name, said, differs)
    if differs:
        raise ConfigError(
            "these exist under Orbit's names but differ from what `orbit gce setup` makes, "
            "and were left as they are: " + "; ".join(differs)
        )


async def _set_up_dns(
    api: GceApi, network: str, said: Callable[[str], None], differs: list[str]
) -> None:
    policies = f"{DNS_URL}/projects/{api.project}/policies"
    name = dns_policy_name(network)
    policy = await _get(api, f"{policies}/{name}")
    if policy is not None:
        if why := _policy_differs(policy, network):
            differs.append(f"the DNS policy {name} {why}")
        else:
            said(f"the DNS policy {name} exists")
        return
    # A network takes one DNS server policy.
    page = await api.call("GET", policies) or {}
    for other in page.get("policies") or ():
        if any(
            _is_network(item.get("networkUrl"), network) for item in other.get("networks") or ()
        ):
            differs.append(
                f"the network {network} has the DNS policy {other.get('name')}, not Orbit's "
                f"{name}, and a network takes one"
            )
            return
    await api.call(
        "POST",
        policies,
        body={
            "name": name,
            "description": (
                "Orbit: the metadata server resolves nothing for a Sandbox, which asks "
                "public resolvers over its own egress"
            ),
            "networks": [{"networkUrl": _network_url(api.project, network)}],
            "alternativeNameServerConfig": {
                "targetNameServers": [{"ipv4Address": UNUSED_RESOLVER, "forwardingPath": "private"}]
            },
            "enableInboundForwarding": False,
            "enableLogging": False,
        },
    )
    said(f"made the DNS policy {name}")


async def _set_up_bucket(
    api: GceApi,
    config: GceProviderConfig,
    name: str,
    said: Callable[[str], None],
    differs: list[str],
) -> None:
    bucket = await _get(api, f"{STORAGE_URL}/b/{name}")
    if bucket is not None:
        if why := _bucket_differs(bucket):
            differs.append(f"the bucket {name} {why}")
        else:
            said(f"the bucket {name} exists")
        return
    try:
        await api.call(
            "POST",
            f"{STORAGE_URL}/b",
            params={"project": api.project},
            body={
                "name": name,
                # Beside the first zone's VMs; GCE images it is read into are global.
                "location": regions(config)[0],
                "storageClass": "STANDARD",
                "iamConfiguration": {
                    "uniformBucketLevelAccess": {"enabled": True},
                    "publicAccessPrevention": "enforced",
                },
                "labels": {MANAGED_LABEL: "true"},
            },
        )
    except GceError as error:
        if error.status == 409:
            raise ConfigError(
                f"the bucket name {name} is taken by another project; set "
                "sandbox.gce.image_staging_bucket to a name of your own"
            ) from error
        raise
    said(f"made the bucket {name}")


async def _get(api: GceApi, url: str) -> dict[str, Any] | None:
    try:
        return await api.call("GET", url)
    except GceError as error:
        if error.not_found:
            return None
        raise


def _network_differs(network: Mapping[str, Any]) -> list[str]:
    problems = []
    if network.get("autoCreateSubnetworks"):
        problems.append("makes its subnetworks itself, not custom ones")
    if int(network.get("mtu") or 1460) != MTU:
        problems.append(f"has the MTU {network.get('mtu') or 1460}, not {MTU}")
    return problems


def _firewall_differs(rule: Mapping[str, Any], wanted: Mapping[str, Any]) -> str | None:
    """How ``rule`` differs from ``wanted`` in what it lets through; None when it does not."""
    if not _is_network(rule.get("network"), last_segment(str(wanted["network"]))):
        return f"belongs to {last_segment(str(rule.get('network')))}"
    if rule.get("disabled"):
        return "is disabled"
    for key in (
        "direction",
        "priority",
        "sourceRanges",
        "destinationRanges",
        "targetTags",
        "allowed",
        "denied",
    ):
        have, want = rule.get(key), wanted.get(key)
        if key == "priority":
            have, want = int(have if have is not None else 1000), int(want)
        if (have or None) != (want or None):
            return f"has {key} {have}, not {want}"
    return None


def _policy_differs(policy: Mapping[str, Any], network: str) -> str | None:
    if not any(
        _is_network(item.get("networkUrl"), network) for item in policy.get("networks") or ()
    ):
        return f"is not bound to the network {network}"
    targets = (policy.get("alternativeNameServerConfig") or {}).get("targetNameServers") or []
    forwarded = [(target.get("ipv4Address"), target.get("forwardingPath")) for target in targets]
    if forwarded != [(UNUSED_RESOLVER, "private")]:
        # Any other server may answer, and a sealed guest would resolve names through it.
        return f"does not forward every query privately to {UNUSED_RESOLVER} alone"
    return None


def _bucket_differs(bucket: Mapping[str, Any]) -> str | None:
    access = bucket.get("iamConfiguration") or {}
    if not (access.get("uniformBucketLevelAccess") or {}).get("enabled"):
        return "has no uniform bucket-level access"
    if access.get("publicAccessPrevention") != "enforced":
        return "does not prevent public access"
    return None


def _ranges(subnetwork: Mapping[str, Any]) -> list[ipaddress.IPv4Network]:
    """Every IPv4 range ``subnetwork`` holds, its secondary ones included."""
    cidrs = [subnetwork.get("ipCidrRange")] + [
        item.get("ipCidrRange") for item in subnetwork.get("secondaryIpRanges") or ()
    ]
    found = []
    for cidr in cidrs:
        if cidr:
            parsed = ipaddress.ip_network(str(cidr), strict=False)
            if isinstance(parsed, ipaddress.IPv4Network):
                found.append(parsed)
    return found


def _free_range(used: Sequence[ipaddress.IPv4Network]) -> ipaddress.IPv4Network:
    """The first /20 of ``SUBNET_BLOCK`` that overlaps none of ``used``, short of its last,
    which holds ``UNUSED_RESOLVER``."""
    assert isinstance(SUBNET_BLOCK, ipaddress.IPv4Network)
    candidates = list(SUBNET_BLOCK.subnets(new_prefix=SUBNET_PREFIX))[:-1]
    for candidate in candidates:
        if not any(candidate.overlaps(taken) for taken in used):
            return candidate
    raise ConfigError(f"no /{SUBNET_PREFIX} of {SUBNET_BLOCK} is free in the network")
