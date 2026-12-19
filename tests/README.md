# Tests

| Directory | Purpose | Infrastructure |
|---|---|---|
| `unit/` | fast in-process behavior | none |
| `conformance/` | reusable public-contract suites, run against each implementation | that implementation's |
| `integration/` | real Sandbox and cross-component behavior | marked by backend |
| `acceptance/` | live provider, model, GPU or GUI qualification | explicit live markers |

## Checks

From the repository root, run the baseline on the revision under review.

```bash
uv lock --check
just lint
just test
uv run pytest packages/orbit-verify/tests
just test-int
```

Use the [Quickstart](../README.md#quickstart) for a credential-free smoke test. Inspect
the scores, the episode count and the files in the printed directories. For an affected
integration, also exercise that integration on a matching host. A skipped case supplies
no evidence for that path.

| Change | Additional check |
|---|---|
| Harness, Gateway dialect or CLI pin | `just test-harnesses` and the affected live acceptance cases |
| VM or Windows | `just test-vm` with `ORBIT_TEST_WINDOWS_IMAGE` for Windows |
| macOS | [Orchard suites](../docs/guides/macos-orchard.md) |
| GCE | [Prepare a project](../docs/guides/gce.md#checking-a-project), then `uv run pytest -m needs_gce` or `-m "needs_gce and not needs_gpu"` without GPU quota. These VMs are billable. |
| Other Provider or hardware | Run its conformance and integration cases with the matching [markers](../pyproject.toml). Check startup, task result and cleanup. |
| Documentation | Follow changed examples from a fresh checkout and check links to their owners. |

`just test-int` selects conformance and integration cases except VMs and CLI installs.
Use `PYTEST_ADDOPTS=-rs` to see why a case was skipped.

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
