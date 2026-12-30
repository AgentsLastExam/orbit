"""Slurm episodes, run as Orbit runs each, in a batch job of an explicitly configured cluster,
on its first node (``tests.support.provider_in_job``); no Docker is needed there."""

from __future__ import annotations

import shlex
from pathlib import Path, PurePosixPath

import pytest

from orbit.core.sandbox import Identity, ImageRef, SandboxRequest
from orbit.core.taskspec import ContainerFeature, NetworkMode, NetworkPolicy, Resources
from orbit.run.checkpoints import Checkpoints
from orbit.run.episode import run_episode
from orbit.run.gateway.server import Gateway
from orbit.run.guestd.protocol import READY_MARGIN_MB
from orbit.run.harnesses.base import CliCommand
from orbit.run.protocol.episode_protocol import EpisodeProtocol
from orbit.run.providers.cluster.job import Allocation
from orbit.run.scaffold import scaffold_task
from orbit.run.secrets import resolve_task_variables
from orbit.run.task_images import prepare_task_image
from orbit.run.tasksets.manifest import load_tasks
from tests.integration.scripted_model import ScriptedModel
from tests.integration.test_validation_rounds import _check as check_rounds
from tests.integration.test_validation_rounds import _episode as rounds_episode
from tests.integration.test_validation_rounds import _task as rounds_task
from tests.integration.test_volume_artifacts import _check as check_volume
from tests.integration.test_volume_artifacts import _episode as volume_episode
from tests.support import CONTAINER_BASE, ScriptedCliHarness, provider_in_job, provider_registry

pytestmark = [pytest.mark.integration, pytest.mark.needs_slurm]

#: Asks the model once through the Gateway at ``argv[1]``, as an agent's CLI does, a question
#: of its own each time, which the Gateway does not answer again from an earlier call.
ASK = """
import json, os, sys, urllib.request
body = {"model": sys.argv[2], "messages": [{"role": "user", "content": os.urandom(8).hex()}]}
request = urllib.request.Request(
    sys.argv[1] + "/v1/chat/completions",
    data=json.dumps(body).encode(),
    headers={"Authorization": "Bearer " + os.environ["GATEWAY_TOKEN"]},
)
print(json.load(urllib.request.urlopen(request, timeout=60))["choices"][0]["message"]["content"])
"""


class GatewayCliHarness(ScriptedCliHarness):
    """The scripted CLI, which first asks the model through the Gateway each turn, as a real
    CLI reaches it: on Slurm, by its Sandbox's tunnel."""

    async def prepare_command(  # type: ignore[no-untyped-def]
        self, prompt_path, sandbox, session, *, native_session_id
    ):
        scripted = await super().prepare_command(
            prompt_path, sandbox, session, native_session_id=native_session_id
        )
        ask = shlex.join(["python3", "-I", "-c", ASK, session.gateway_url, session.model])
        return CliCommand(
            f"{ask} > /dev/null\n{scripted.script}",
            {"GATEWAY_TOKEN": session.token},
            scripted.session_id,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shared", "snapshot", "separate"])
async def test_an_agent_improves_over_validation_rounds_in_one_slurm_job(
    tmp_path: Path, mode: str
) -> None:
    """Every turn's solver and every verifier, booted from a round's snapshot or of an image
    of its own, runs in the job, from its nodes' own stores."""
    provider = provider_in_job()
    try:
        root = rounds_task(tmp_path / f"rounds-slurm-{mode}", mode)
        result = await rounds_episode(tmp_path, root, provider)
        check_rounds(result)
        assert provider.snapshots == {}
        kept = await provider.list_retained()
        assert not [record for record in kept if record["episode"] == result.episode_id]
    finally:
        await provider.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "validation"), [("separate", None), ("snapshot", None), ("shared", "separate")]
)
async def test_an_agent_works_in_a_volume_candidate_in_one_slurm_job(
    tmp_path: Path, mode: str, validation: str | None
) -> None:
    """Every turn's solver and every verifier, a separate one of the verifier's image
    included, runs in the job; the candidate is a volume on the solver's disk, which every
    snapshot keeps where it is and every verifier views from its own disk."""
    provider = provider_in_job()
    try:
        result = await volume_episode(tmp_path, mode, validation, provider)
        check_volume(result, mode, validation)
        assert provider.snapshots == {}
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_every_turn_reaches_the_gateway_through_its_tunnel_over_slurm_rounds(
    tmp_path: Path,
) -> None:
    """Each turn's solver reaches the Gateway through its node's tunnel, and the save of each
    solver whose tunnel is open succeeds."""
    model = ScriptedModel()
    provider = provider_in_job()
    gateway = Gateway(
        api_key="host-only",
        upstream=await model.start(),
        dialect="openai-chat-completions",
        host="127.0.0.1",
    )
    try:
        gateway_url = await gateway.start()
        checkpoints = Checkpoints(tmp_path)
        task = load_tasks(rounds_task(tmp_path / "rounds-slurm-gateway", "snapshot"))[0]
        resolve_task_variables([task], oracle=False, protected={})
        result = await run_episode(
            task,
            EpisodeProtocol(GatewayCliHarness(), validation_rounds=task.spec.validation_rounds),
            provider_registry(provider),
            run_dir=tmp_path / "runs",
            gateway=gateway,
            gateway_url=gateway_url,
            model="scripted-model",
            checkpoints=checkpoints,
        )
        assert not checkpoints.record.exists()
        assert not [r for r in await provider.list_retained() if r["episode"] == result.episode_id]
    finally:
        await gateway.stop()
        await model.stop()
        await provider.close()
    check_rounds(result)
    assert len(model.requests) == 3


@pytest.mark.asyncio
async def test_a_save_outlasts_a_guest_session_whose_srun_was_killed() -> None:
    """A guest session whose process on Orbit's side was killed leaves Podman a session it
    never saw end, which fails the save's first ``podman stop``: the save still keeps the
    Sandbox's disk (the Provider's AGENTS.md)."""
    provider = provider_in_job()
    request = SandboxRequest(
        episode_id="slurm-lost-session",
        prepared_image=await provider.prepare_image(
            ImageRef(kind="container", reference=CONTAINER_BASE)
        ),
        resources=Resources(cpus=2, memory_mb=2048),
        network=NetworkPolicy(mode=NetworkMode.BLOCK),
        retention="snapshot",
    )
    sandbox = await provider.create(request)
    kept = str(PurePosixPath(sandbox.agent_home) / "kept.txt")
    try:
        await sandbox.write_file(kept, b"kept", identity=Identity.AGENT)
        lost = sandbox._file_client._transport._proc  # type: ignore[attr-defined]
        lost.kill()
        await lost.wait()
        retained = await sandbox.snapshot(roles=("solver",), reason="test")
    finally:
        await sandbox.destroy()
    try:
        booted = await provider.create(request.model_copy(update={"snapshot": retained.handle}))
        async with booted:
            assert await booted.read_file(kept) == b"kept"
    finally:
        await provider.destroy_retained(retained.handle)
        await provider.close()


#: The agent's work in its home: data, its sum, a hard and a symbolic link, a FIFO, a
#: directory of its own mode, and a file with an extended attribute.
WORK = (
    "cd && head -c 300M /dev/urandom > data && md5sum data > sum && ln data hard && "
    "ln -s data soft && mkfifo pipe && mkdir -p d/e && echo x > d/e/f && chmod 750 d && "
    'python3 -c \'import os; os.setxattr("sum", "user.kept", b"yes")\''
)
#: What it finds of that work, and of root's deletions, once booted from the snapshot.
CHECK = (
    "cd && md5sum -c --quiet sum && test $(stat -c %i data) = $(stat -c %i hard) && "
    "test $(readlink soft) = data && test -p pipe && test $(stat -c %a d) = 750 && "
    'cat d/e/f && python3 -c \'import os; print(os.getxattr("sum", "user.kept").decode())\' && '
    "! test -e /etc/issue && ! test -e /usr/share/doc && cat /kept"
)


async def _free_mb(sandbox) -> int:  # type: ignore[no-untyped-def]
    result = await sandbox.exec(["df", "-B1M", "--output=avail", "/"], identity=Identity.AGENT)
    assert result.ok, result.stderr
    return int(result.stdout.split()[-1])


@pytest.mark.asyncio
async def test_a_snapshot_keeps_the_agents_disk_and_counts_it_against_storage() -> None:
    """What the agent and root wrote and deleted under gVisor's overlay of the root, on the
    Sandbox's disk, is in the snapshot, written out for a later job and booted from in one; a
    Sandbox booted from it has what its storage_mb leaves beside it free, and a snapshot of
    that Sandbox keeps both."""
    provider = provider_in_job()
    try:
        request = SandboxRequest(
            episode_id="slurm-disk",
            prepared_image=await provider.prepare_image(
                ImageRef(kind="container", reference=CONTAINER_BASE)
            ),
            resources=Resources(cpus=2, memory_mb=2048, storage_mb=2048),
            network=NetworkPolicy(mode=NetworkMode.BLOCK),
            retention="snapshot",
        )
        sandbox = await provider.create(request)
        try:
            assert sandbox.allocation.storage_mb >= 2048
            # As it was ready, but for what its desktop has written or removed since.
            allotted, free = sandbox.allocation.storage_mb, await _free_mb(sandbox)
            assert abs(free - allotted) < READY_MARGIN_MB, (allotted, free)
            made = await sandbox.exec(["sh", "-c", WORK], identity=Identity.AGENT, timeout_sec=300)
            assert made.ok, made.stderr
            removed = await sandbox.exec(
                ["sh", "-c", "rm /etc/issue && rm -rf /usr/share/doc && echo kept > /kept"]
            )
            assert removed.ok, removed.stderr
            first = await sandbox.snapshot(roles=("solver",), reason="disk")
        finally:
            await sandbox.destroy()
    finally:
        # Kept by its Run, it was written out as it was saved: a later job boots from that.
        await provider.close()
    provider = provider_in_job()
    second = None
    try:
        booted = await provider.create(request.model_copy(update={"snapshot": first.handle}))
        async with booted:
            seen = await booted.exec(["sh", "-c", CHECK], identity=Identity.AGENT)
            assert (seen.ok, seen.stdout.split()) == (True, ["x", "yes", "kept"]), seen.stderr
            # The 300 MiB the snapshot holds, and the little Orbit wrote besides, count.
            held = -(-provider.snapshots[first.handle].written[0] >> 20)
            assert 300 <= held < 300 + 128, held
            room = 2048 - held + READY_MARGIN_MB
            # The restored desktop can allocate additional blocks at startup.
            assert abs(booted.allocation.storage_mb - room) < READY_MARGIN_MB
            assert abs(await _free_mb(booted) - booted.allocation.storage_mb) < READY_MARGIN_MB
            changed = await booted.exec(
                ["sh", "-c", "cd && rm data hard && rm -rf d && head -c 100M /dev/zero > more"],
                identity=Identity.AGENT,
            )
            assert changed.ok, changed.stderr
            second = await booted.snapshot(roles=("solver",), reason="disk again")
        again = await provider.create(request.model_copy(update={"snapshot": second.handle}))
        async with again:
            left = await again.exec(
                [
                    "sh",
                    "-c",
                    "cd && test ! -e data && test ! -e hard && test ! -e d && test -L soft && "
                    "test -p pipe && test -s sum && wc -c < more",
                ],
                identity=Identity.AGENT,
            )
            assert (left.ok, left.stdout.strip()) == (True, str(100 << 20)), left.stderr
            # Deleting both names releases the original 300 MiB. The new file
            # counts once, with a little space for other files on the desktop.
            now = -(-provider.snapshots[second.handle].written[0] >> 20)
            assert 100 <= now < 100 + 128, now
            assert again.allocation.storage_mb >= 2048 - now - READY_MARGIN_MB
    finally:
        for retained in (first, second):
            if retained is not None:
                await provider.destroy_retained(retained.handle)
        await provider.close()


@pytest.mark.asyncio
async def test_slurm_reuses_the_prepared_image_over_independent_writable_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each turn restores its own changes over the exact same image."""
    saved: list[tuple[str, dict[str, dict[str, object]]]] = []
    save = Allocation.save

    async def recorded(job: Allocation, index: str, *, nodes: int, timeout: int = 1800):  # type: ignore[no-untyped-def]
        done = await save(job, index, nodes=nodes, timeout=timeout)
        saved.extend(done)
        return done

    monkeypatch.setattr(Allocation, "save", recorded)
    provider = provider_in_job()
    try:
        result = await volume_episode(tmp_path, "snapshot", None, provider)
    finally:
        await provider.close()
    check_volume(result, "snapshot", None)
    assert len(saved) == 3
    assert len({image for image, _ in saved}) == 1
    layers: set[str] = set()
    for _, mounts in saved:
        assert mounts["/"]["kind"] == "root"
        for mount in mounts.values():
            assert layers.isdisjoint(mount["layers"])  # type: ignore[arg-type]
            layers.update(mount["layers"])  # type: ignore[arg-type]


#: An image that declares a VOLUME it holds a file in.
SEEDED = "FROM {base}\nRUN mkdir /seed && echo seeded > /seed/f\nVOLUME /seed\n"
#: Fills the directory ``argv[1]`` 32 MiB at a time until a write fails: the MiB written and
#: the error's number.
FILL = """
import os, sys
written = 0
try:
    with open(os.path.join(sys.argv[1], "fill"), "wb") as file:
        while True:
            file.write(os.urandom(32 << 20))
            file.flush()
            os.fsync(file.fileno())
            written += 32
except OSError as error:
    print(written, error.errno)
"""


@pytest.mark.asyncio
async def test_a_sandboxs_root_and_every_volume_share_one_disk(tmp_path: Path) -> None:
    """Its root, a volume candidate, a VOLUME of its image and a container engine's storage
    are on one disk of its storage_mb, each volume holding what the image holds there: df
    shows that disk on each, and a write past it fails with ENOSPC wherever it lands. A
    Sandbox booted from its snapshot sees what it wrote in the candidate and the VOLUME."""
    provider = provider_in_job()
    root = scaffold_task(tmp_path / "seeded")
    (root / "environment" / "Dockerfile").write_text(SEEDED.format(base=CONTAINER_BASE))
    retained = None
    try:
        request = SandboxRequest(
            episode_id="slurm-one-disk",
            prepared_image=await prepare_task_image(load_tasks(root)[0], provider),
            resources=Resources(
                cpus=2,
                memory_mb=2048,
                storage_mb=1024,
                container_features=(ContainerFeature.NESTED_CONTAINERS,),
            ),
            network=NetworkPolicy(mode=NetworkMode.BLOCK),
            volumes=("/etc/apt",),
        )
        sandbox = await provider.create(request)
        try:
            assert sandbox.volumes == ("/etc/apt",)
            paths = ["/etc/apt", "/seed", "/var/lib/docker", "/"]
            sizes = await sandbox.exec(["df", "-B1M", "--output=size", *paths])
            assert len(set(sizes.stdout.split()[1:])) == 1, sizes.stdout
            seeded = await sandbox.exec(
                ["sh", "-c", "cat /seed/f && test -e /etc/apt/sources.list"]
            )
            assert (seeded.ok, seeded.stdout.strip()) == (True, "seeded"), seeded.stderr
            for path in paths:
                filled = await sandbox.exec(["python3", "-c", FILL, path], timeout_sec=300)
                written, errno = map(int, filled.stdout.split())
                assert errno == 28, (path, filled.stdout, filled.stderr)
                assert abs(written - sandbox.allocation.storage_mb) <= 64, (path, written)
                removed = await sandbox.exec(["rm", path.rstrip("/") + "/fill"])
                assert removed.ok, removed.stderr
            wrote = await sandbox.exec(
                ["sh", "-c", "echo agent > /seed/g && echo agent > /etc/apt/x"]
            )
            assert wrote.ok, wrote.stderr
            retained = await sandbox.snapshot(roles=("solver",), reason="one disk")
        finally:
            await sandbox.destroy()
        booted = await provider.create(request.model_copy(update={"snapshot": retained.handle}))
        async with booted:
            assert booted.volumes == ("/etc/apt",)
            seen = await booted.exec(
                ["sh", "-c", "cat /seed/f /seed/g /etc/apt/x && test -e /etc/apt/sources.list"]
            )
            assert (seen.ok, seen.stdout.split()) == (True, ["seeded", "agent", "agent"])
    finally:
        if retained is not None:
            await provider.destroy_retained(retained.handle)
        await provider.close()
