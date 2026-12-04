"""The cluster worker's stand-in for Podman: what it reads of references, Dockerfiles, CDI
specs and Podman's templates, and the NUMA workaround of a GPU Sandbox."""

import io
import json
import subprocess
import tarfile
from pathlib import Path

import pytest

from orbit.core.taskspec import ContainerFeature
from orbit.run.providers.cluster import podman_stand_in as stand_in
from orbit.run.providers.cluster import worker
from orbit.run.providers.docker import gvisor

pytestmark = pytest.mark.unit


def test_references_are_named_as_podman_names_them():
    normalize = stand_in.Store.normalize
    assert normalize("python:3.12-slim-bookworm") == "docker.io/library/python:3.12-slim-bookworm"
    assert normalize("library/ubuntu") == "docker.io/library/ubuntu:latest"
    assert (
        normalize("ghcr.io/agentslastexam/orbit-gvisor:0.1.0")
        == "ghcr.io/agentslastexam/orbit-gvisor:0.1.0"
    )
    assert normalize("localhost/orbit-snapshot:3") == "localhost/orbit-snapshot:3"
    assert normalize("registry:5000/team/image") == "registry:5000/team/image:latest"


@pytest.mark.parametrize(
    ("name", "registry", "repo"),
    [
        ("alpine:3.22", "registry-1.docker.io", "library/alpine"),
        ("docker.io/library/alpine:3.22", "registry-1.docker.io", "library/alpine"),
        ("registry.example:5000/team/image", "registry.example:5000", "team/image"),
    ],
)
def test_from_fetches_pinned_base_by_digest(tmp_path, monkeypatch, name, registry, repo):
    store = stand_in.Store(
        stand_in.Options(root=str(tmp_path / "root"), runroot=str(tmp_path / "run"))
    )
    build = stand_in.Build(store, tmp_path, {}, proxies=False)
    digest = "sha256:" + "a" * 64
    requests = []

    def fetch(url, token, accept="*/*"):
        requests.append(url)
        if "/manifests/" in url:
            result = {"config": {"digest": digest}, "layers": []}
        else:
            result = {"config": {"User": "root"}}
        response = io.BytesIO(json.dumps(result).encode())
        response.headers = {"Docker-Content-Digest": digest}
        return response

    monkeypatch.setattr(stand_in, "registry_token", lambda *_: None)
    monkeypatch.setattr(stand_in, "registry_get", fetch)
    build.do_from(f"{name}@{digest}")
    assert requests == [
        f"https://{registry}/v2/{repo}/manifests/{digest}",
        f"https://{registry}/v2/{repo}/blobs/{digest}",
    ]
    assert build.config["User"] == "root"


def test_run_leaves_expansion_to_the_images_shell(tmp_path, monkeypatch):
    store = stand_in.Store(
        stand_in.Options(
            root=str(tmp_path / "root"), runroot=str(tmp_path / "run"), tmpdir=str(tmp_path / "tmp")
        )
    )
    build = stand_in.Build(store, tmp_path, {}, proxies=False)
    build.do_arg("GREETING=hello")
    build.do_arg("TARGET=from-arg")
    build.do_env("TARGET=from-image")
    build.do_shell('["/bin/sh", "-eu", "-c"]')
    ran = []

    def run(*argv, **kwargs):
        if argv[0] == "crun" and "--bundle" in argv:
            bundle = Path(argv[argv.index("--bundle") + 1])
            process = json.loads((bundle / "config.json").read_text())["process"]
            env = dict(item.partition("=")[::2] for item in process["env"])
            ran.append(process["args"][:-1])
            return subprocess.run(process["args"], env=env, check=True)
        if argv[0] == "crun" and "delete" in argv:
            return subprocess.CompletedProcess(argv, 0)
        return subprocess.run(argv, check=True)

    monkeypatch.setattr(stand_in, "run", run)
    build.do_run('value="$GREETING $TARGET"; test "$value" = "hello from-image"')
    assert ran == [["/bin/sh", "-eu", "-c"]]


def test_dockerfile_instructions_and_continuations():
    dockerfile = (
        "# a comment\nFROM python:3.12 AS base\n\n"
        "RUN apt-get update \\\n    && apt-get install -y sudo\n"
        'RUN --mount=type=bind,from=python,target=/tmp/python ["/bin/sh", "setup.sh"]\n'
        "COPY --chmod=0755 tool /usr/local/bin/tool\nUSER researcher\n"
    )
    assert stand_in.instructions(dockerfile) == [
        ("FROM", "python:3.12 AS base"),
        ("RUN", "apt-get update      && apt-get install -y sudo"),
        ("RUN", '--mount=type=bind,from=python,target=/tmp/python ["/bin/sh", "setup.sh"]'),
        ("COPY", "--chmod=0755 tool /usr/local/bin/tool"),
        ("USER", "researcher"),
    ]


def test_from_builds_on_the_image_it_pulls(tmp_path, monkeypatch):
    store = stand_in.Store(
        stand_in.Options(root=str(tmp_path / "root"), runroot=str(tmp_path / "run"))
    )
    pulled = {"layers": ["l1"], "config": {"User": "researcher"}, "os": "linux"}
    monkeypatch.setattr(stand_in, "pull", lambda store, ref: store.add_image(dict(pulled), [ref]))
    build = stand_in.Build(store, tmp_path, {}, proxies=False)
    build.do_from("python:3.12 AS base")
    assert build.layers == ["l1"] and build.config == {"User": "researcher"}


def test_a_container_never_started_is_stopped_without_its_runtime(tmp_path, monkeypatch):
    store = stand_in.Store(
        stand_in.Options(root=str(tmp_path / "root"), runroot=str(tmp_path / "run"))
    )
    monkeypatch.setattr(stand_in, "run", lambda *argv, **kwargs: pytest.fail(f"ran {argv}"))
    stand_in.stop_container(store, {"id": "c", "runtime": "runsc", "runtime_flags": []}, 1)


def test_image_whiteouts_apply_before_new_entries_and_unlink_only_the_named_entry(tmp_path):
    layer = tmp_path / "layer"
    data = layer / "data"
    data.mkdir(parents=True)
    (data / "old").write_text("old")
    (layer / "link").symlink_to("data/old")
    (layer / "kept").write_text("keep")
    archive = tmp_path / "layer.tar"
    with tarfile.open(archive, "w") as tar:
        new = tarfile.TarInfo("data/new")
        new.size = 3
        tar.addfile(new, io.BytesIO(b"new"))
        for name in ("data/.wh..wh..opq", ".wh.link"):
            tar.addfile(tarfile.TarInfo(name))

    stand_in.unpack(str(archive), layer)
    assert sorted(p.name for p in layer.iterdir()) == ["data", "kept"]
    assert list(data.iterdir()) == [data / "new"]
    assert (data / "new").read_text() == "new"


def test_whiteout_requires_its_resolved_parent_in_the_image(tmp_path, monkeypatch):
    layer = tmp_path / "image"
    layer.mkdir()
    archive = tmp_path / "layer.tar"
    with tarfile.open(archive, "w") as tar:
        tar.addfile(tarfile.TarInfo("data/.wh.old"))

    # Exercise the boundary check independently of host paths or filesystem permissions.
    resolve = Path.resolve

    def resolved(path, *args, **kwargs):
        if path == layer / "data":
            return tmp_path / "unrelated"
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolved)
    with pytest.raises(stand_in.Failure, match="whiteout parent outside the image"):
        stand_in.unpack(str(archive), layer)


def test_an_empty_whiteout_name_is_rejected(tmp_path):
    archive = tmp_path / "layer.tar"
    with tarfile.open(archive, "w") as tar:
        tar.addfile(tarfile.TarInfo(".wh."))
    layer = tmp_path / "layer"
    layer.mkdir()
    with pytest.raises(stand_in.Failure, match="invalid image whiteout name"):
        stand_in.unpack(str(archive), layer)


def test_the_templates_the_worker_formats():
    image = {
        "Id": "ab" * 32, "RepoDigests": ["docker.io/library/python@sha256:00"], "Os": "linux",
        "Architecture": "arm64", "Config": {"User": "", "Volumes": None},
        "Labels": {"orbit.gvisor.build": "316575b30acc"},
        "RootFS": {"Layers": ["a", "b", "c"]},
    }  # fmt: skip
    render = stand_in.render
    assert render("{{.Id}}", image) == "ab" * 32
    assert render("{{.Os}}/{{.Architecture}}", image) == "linux/arm64"
    assert render("{{json .RepoDigests}}", image) == '["docker.io/library/python@sha256:00"]'
    assert render('{{index .Labels "orbit.gvisor.build"}}', image) == "316575b30acc"
    assert render("{{len .RootFS.Layers}}", image) == "3"
    assert render("{{.Config.User}}", image) == ""
    assert render("{{json .Config.Volumes}}", image) == "null"
    container = {
        "State": {"Pid": 42, "ConmonPid": 41},
        "NetworkSettings": {"SandboxKey": "/run/netns/x"},
    }
    assert (
        render("{{.State.ConmonPid}} {{.NetworkSettings.SandboxKey}}", container)
        == "41 /run/netns/x"
    )


def test_the_containers_the_worker_creates_are_understood():
    features = [ContainerFeature.MOUNT, ContainerFeature.NESTED_CONTAINERS]
    argv = worker.creating(
        ["podman"], {"runsc": "/opt/runsc", "directory": "/store"}, "sandbox-1", "d1",
        environment=["--http-proxy=false", "--env-host=false", "--env=A=1"], shm_mb=1024,
        runtime_args=gvisor.podman_runtime(features)[1], limit=Path("/sys/fs/cgroup/job"),
    )  # fmt: skip
    argv += [*worker.attaching(["GPU-a"]), "--volume=/store/v:/data", "--annotation=a=b", "image"]
    found, rest = stand_in.parse(argv[2:], set(), stand_in.CREATE_OPTIONS)
    assert rest == ["image"]
    assert "SYS_ADMIN" in found["--cap-add"]
    assert found["--device"] == ["nvidia.com/gpu=GPU-a"]
    with pytest.raises(stand_in.Failure, match="unsupported option --privileged"):
        stand_in.parse(["--privileged", "image"], set(), stand_in.CREATE_OPTIONS)


def test_a_gpu_is_attached_by_the_nodes_cdi_spec(tmp_path, monkeypatch):
    (tmp_path / "nvidia.yaml").write_text(
        "kind: nvidia.com/gpu\n"
        "devices:\n"
        "- name: GPU-a\n"
        "  containerEdits:\n"
        "    deviceNodes: [{path: /dev/nvidia0}]\n"
        "containerEdits:\n"
        "  env: [NVIDIA_VISIBLE_DEVICES=void]\n"
    )
    monkeypatch.setattr(stand_in, "CDI_DIRS", (str(tmp_path), str(tmp_path / "absent")))
    assert stand_in.cdi_edits(["nvidia.com/gpu=GPU-a"]) == [
        {"env": ["NVIDIA_VISIBLE_DEVICES=void"]},
        {"deviceNodes": [{"path": "/dev/nvidia0"}]},
    ]
    with pytest.raises(stand_in.Failure, match=r"no CDI device nvidia\.com/gpu=GPU-b"):
        stand_in.cdi_edits(["nvidia.com/gpu=GPU-b"])


def test_mems_allowed_is_printed_as_linux_prints_it():
    assert stand_in.mems_allowed(0) == "00000000,00000001"
    assert stand_in.mems_allowed(33) == "00000000,00000001"
    assert stand_in.mems_allowed(64) == "00000000,00000000,00000001"


def test_the_numa_fix_is_only_for_hosts_with_numa_nodes_past_3(tmp_path, monkeypatch):
    store = stand_in.Store(
        stand_in.Options(root=str(tmp_path / "root"), runroot=str(tmp_path / "run"))
    )
    monkeypatch.setattr(stand_in, "highest_numa_node", lambda: 3)
    assert stand_in.numa_fix(store) is None


def test_a_gpu_sandbox_preloads_the_numa_fix_ahead_of_its_own(tmp_path):
    library = f"{stand_in.NUMA_FIX_DIR}/{stand_in.NUMA_FIX_LIBRARY}"
    spec = {"process": {"env": ["PATH=/bin"]}, "mounts": [], "linux": {"devices": []}}
    stand_in.apply_cdi(spec, tmp_path, [], tmp_path / "fix")
    assert f"LD_PRELOAD={library}" in spec["process"]["env"]
    assert spec["mounts"][-1]["destination"] == stand_in.NUMA_FIX_DIR
    spec = {"process": {"env": ["LD_PRELOAD=/opt/own.so"]}, "mounts": [], "linux": {"devices": []}}
    stand_in.apply_cdi(spec, tmp_path, [], tmp_path / "fix")
    assert spec["process"]["env"] == [f"LD_PRELOAD={library} /opt/own.so"]
    spec = {"process": {"env": []}, "mounts": [], "linux": {"devices": []}}
    stand_in.apply_cdi(spec, tmp_path, [])
    assert spec["process"]["env"] == [] and spec["mounts"] == []


def test_snapshot_keeps_its_new_layer_while_another_sandbox_is_removed(
    tmp_path, monkeypatch, capfdbinary
):
    options = stand_in.Options(
        root=str(tmp_path / "root"), runroot=str(tmp_path / "run"), tmpdir=str(tmp_path)
    )
    store = stand_in.Store(options)
    base, layer = store.new_layer()
    (layer / "seed").write_text("from the image")
    image = store.add_image({"layers": [base], "config": {}})
    for name in ("solver-saved", "sibling"):
        overlay = store.root / "overlay" / name
        (overlay / "upper").mkdir(parents=True)
        meta = {
            "id": name, "name": name, "image": image, "layers": [base], "env": [],
            "dir": str(store.root / "containers" / name), "upper": str(overlay / "upper"),
            "merged": str(overlay / "merged"),
        }  # fmt: skip
        store.save_container(meta)
        with store.index() as data:
            data["containers"][name] = name
    upper = Path(store.container("solver-saved")["upper"])
    (upper / "result").write_text("the solver's work")
    run = stand_in.run

    def remove_sibling_after_copy(*argv, **kwargs):
        done = run(*argv, **kwargs)
        if argv[0] == "cp":
            stand_in.cmd_rm(stand_in.Store(options), ["-f", "sibling"])
        return done

    monkeypatch.setattr(stand_in, "run", remove_sibling_after_copy)
    stand_in.cmd_commit(store, ["-q", "solver-saved", "snapshot"])
    snapshot = capfdbinary.readouterr().out.decode().strip()
    assert store.container("sibling") is None
    stand_in.cmd_save(store, [snapshot])
    archive = tmp_path / "snapshot.tar"
    archive.write_bytes(capfdbinary.readouterr().out)
    restored = stand_in.Store(
        stand_in.Options(
            root=str(tmp_path / "restore"), runroot=str(tmp_path / "run"), tmpdir=str(tmp_path)
        )
    )
    stand_in.cmd_load(restored, ["-i", str(archive)])
    lower, upper = (restored.layer(lid) for lid in restored.image(snapshot)["layers"])
    assert (lower / "seed").read_text() == "from the image"
    assert (upper / "result").read_text() == "the solver's work"
