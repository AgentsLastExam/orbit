# Tests

| Directory | Purpose | Infrastructure |
|---|---|---|
| `unit/` | fast in-process behavior | none |
| `conformance/` | reusable public-contract suites, run against each implementation | that implementation's |
| `integration/` | real Sandbox and cross-component behavior | marked by backend |
| `acceptance/` | live provider, model, GPU or GUI qualification | explicit live markers |

```bash
just test             # unit tests
just test-int         # conformance and integration, without VMs and agent CLI installs
just test-harnesses   # every pinned agent CLI, really installed (needs_cli_install)
just test-vm          # VM Sandboxes on KVM (needs_kvm)
just lint             # formatting, lint and import boundaries
```

A unit test fails after 60 seconds, so one waiting for something its fake never does fails
with the stack it was waiting in instead of blocking the suite. `just test-int` runs four
test files at a time (`pytest -n 4 --dist loadfile`), so an integration test neither relies
on what another file leaves behind nor assumes it is alone on the Host. The gVisor tests run
only where that runtime is installed as the
[Providers README](../packages/orbit-run/src/orbit/run/providers/README.md) describes, and
the runc tests only under a rootful Docker daemon.
`ORBIT_TEST_CLI_OS=macos just test-harnesses` runs the CLI installs in a macOS VM on a Mac
with a local Orchard ([macOS guide](../docs/guides/macos-orchard.md)).

Tests that need infrastructure carry the matching `needs_*` marker from `pyproject.toml`
so that local and CI runs select them deliberately.

Live acceptance tests that call models are billed, so CI does not run them: a change to
what one covers runs it locally before merging. Most run only with
`ORBIT_RUN_LIVE_ACCEPTANCE=1`; the Judge tests instead skip without their provider's key,
and an Agent Judge test also without its CLI version variable. Its subscription cases run
only with `ORBIT_LIVE_SUBSCRIPTION_JUDGE=1` and spend the checkout's login instead of the
key. These tests load the checkout's `.env` before importing test modules (`ORBIT_ENV_FILE`
points every worktree at one file) and resolve keys and endpoints exactly as `orbit` does.
`ORBIT_LIVE_ANTHROPIC_MODEL` and `ORBIT_LIVE_OPENAI_MODEL` choose the models.

`tests/conformance/test_harbor_atif.py` checks the ATIF model against Harbor's schema in
`tests/fixtures/atif-v1.8.schema.json`. After reviewing a Harbor version change, regenerate
it from the repository root, with `HARBOR` naming a Harbor checkout, and commit it with the
matching model changes:

```bash
uv run --project "$HARBOR" python -c \
  'import json; from pathlib import Path; from harbor.models.trajectories import Trajectory; Path("tests/fixtures/atif-v1.8.schema.json").write_text(json.dumps(Trajectory.model_json_schema(), indent=2, sort_keys=True) + "\n")'
```
