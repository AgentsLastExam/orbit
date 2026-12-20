# Run episodes on Daytona

The Daytona backend runs Linux container Tasks on [Daytona](https://www.daytona.io)'s cloud
instead of the local Docker daemon. Use it when the Host cannot run enough sandboxes at
once. Docker stays on the Host: it builds and checks each Task image, and the Provider
pushes the result to Daytona. Linux and Windows VMs stay with the QEMU or GCE backend, macOS
VMs with the local Orchard. How the backend holds Orbit's guarantees on Daytona is in
[Providers](../../packages/orbit-run/src/orbit/run/providers/daytona/README.md#daytona).

## Before the first run

- **A Daytona organization on Tier 3 or Tier 4.** Orbit switches the network of a sandbox
  whose Task is not `public` on and off while it runs, which Daytona allows only at those
  tiers; on a lower tier the first switch fails with a message saying so.
- **An API key** from the Daytona dashboard, in the checkout's `.env`:

  ```bash
  ORBIT_DAYTONA_API_KEY=<your key>
  ```

  The key stays on the Host. To use another variable, set
  `sandbox.daytona.api_key_env` to its name.
- **`docker` and the OpenSSH client `ssh` on the Host**: guestd and the Gateway tunnel run
  over SSH. Daytona's gateway host key is recorded in `daytona/known_hosts` under the Orbit
  cache (`~/.cache/orbit` by default) on first use; delete that file if Daytona rotates it.

## Select the backend

Name `daytona` in the Run's Providers, in a run TOML or with `--set` on the command line.
This list sends every container Task to Daytona and every VM Task to QEMU or Orchard; a
Linux or Windows VM Task can go to [GCE](gce.md) instead
([Provider selection](../specs/sandbox-image.md#provider-selection)):

```toml
[sandbox]
providers = ["daytona", "qemu", "orchard"]

[sandbox.daytona]
target = "us"                # Daytona region
lifetime_hours = 24          # Daytona deletes a sandbox this long after creation
retained_lifetime_hours = 72 # the same for a sandbox the Run keeps
```

```bash
uv run orbit run TASK --agent claude-code \
  --set 'sandbox.providers=["daytona", "qemu", "orchard"]'
```

A Sandbox Daytona cannot serve, such as one whose memory is not a whole number of GiB or
that needs the `perf` container feature, goes to the next listed Provider that serves it
([what Daytona serves](../../packages/orbit-run/src/orbit/run/providers/README.md#provider-ids-and-profiles)).
Daytona keeps no snapshots, so a solver kept as a snapshot
(`sandbox_retention.solver = "snapshot"`), and the solver and verifier of a Task with
snapshot verification, go to another listed Provider too.

## GPU Tasks

A Task that sets `[environment].gpus` gets that many GPUs in Daytona's GPU region, which
Daytona chooses itself, of a model its `gpu_types` accepts
([GPU models](../../packages/orbit-run/src/orbit/run/providers/README.md#gpu-models)). The
organization needs GPU quota there; Daytona's usage report lists it per region. GPU
sandboxes are billed per GPU while they exist, and a kept one runs until
`retained_lifetime_hours`. The first GPU episode of an image also waits for Daytona to pull
it into the GPU region.

## Tasks with an allowlist or a blocklist

A Task with `[agent].network_mode = "allowlist"` or `"blocklist"` reaches the hosts its list
admits through the egress proxy on your machine, carried into the sandbox over SSH, as it
does on Docker. Its downloads therefore pass through your machine's connection.

## Checking an organization

To check that an organization gives every guarantee, run the Daytona suites with the API
key in the environment. `ORBIT_TEST_DAYTONA_GPU=1` runs them on GPU sandboxes as well, which
costs a few GPU-minutes:

```bash
ORBIT_TEST_DAYTONA_GPU=1 uv run pytest -m needs_daytona tests/conformance/test_provider_daytona.py tests/integration/test_daytona_episode.py
```

## What it creates in your organization

- **Sandboxes** labeled `orbit.run.managed=true`, deleted when the episode ends, or by
  Daytona after `lifetime_hours` if a run dies first. One the Run keeps has
  `retained_lifetime_hours` instead; `orbit sandbox list` lists it and
  `orbit sandbox destroy daytona:<id>` removes it. Both touch only sandboxes with Orbit's
  labels, so other tools in a shared organization are not affected.
- **One registry entry**, `orbit-transient`, which Orbit creates and keeps current so that
  Daytona can build from the images it pushes; it also keeps `ale-transient`, the entry of
  Orbit's earlier name, current while the organization has it. Leave them in place. Daytona
  removes pushed images on its own schedule, and Orbit pushes again when one is gone.

Nothing else: no snapshots, so Daytona's snapshot quota is not used.

## Limits to know

- **Memory is whole GiB.** A Task with `memory_mb = 1536` is not rounded: Daytona does not
  serve it.
- **Quotas.** A create Daytona rate-limits waits for up to five minutes; a quota or
  capacity refusal fails the episode with Daytona's message.
- **Cold start.** The first episode of an image pushes it to Daytona, which takes minutes
  for a large desktop base; later sandboxes start in seconds.
- **The SSH session is the sandbox's lifeline.** If it drops, the tunnel reconnects but an
  operation in flight fails, as it would if a `docker exec` session died.
- **Daytona sees the sandbox.** The image and everything run in it are on Daytona's
  infrastructure.

## When something fails

| Message | Cause |
|---|---|
| `Daytona rejected the API key` | `ORBIT_DAYTONA_API_KEY` is wrong or for another organization |
| `would not change the sandbox's network settings at runtime` | the organization is below Tier 3; the message ends with Daytona's reason |
| `is not a whole number of GiB` | the Task's `memory_mb` is not a multiple of 1024 |
| `can still reach Daytona's daemon` | the sandbox could not be sealed, and Orbit deleted it. Report it with the image |
| `REMOTE HOST IDENTIFICATION HAS CHANGED` | delete the `daytona/known_hosts` file in the Orbit cache |
