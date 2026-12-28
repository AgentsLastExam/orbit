from __future__ import annotations

import fnmatch
import io
import json
import os
import shutil
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.support import edit_task_config

from orbit.core.errors import AssetError
from orbit.run.assets import (
    _mark_clean,
    asset_status,
    observe_task_assets,
    pull_assets,
    select_asset_repositories,
)
from orbit.run.tasksets.manifest import load_tasks

pytestmark = pytest.mark.unit


def test_recursive_selection_deduplicates_overlapping_roots(write_task_repo) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo("ale-tasks-demo", tasks=("one", "two"))
    selections = select_asset_repositories(
        [repository / "tasks/one", repository / "tasks", repository]
    )
    assert len(selections) == 1
    assert [task.source.task_relative_path for task in selections[0].tasks] == [  # type: ignore[attr-defined]
        "tasks/one",
        "tasks/two",
    ]


def test_task_local_assets_have_one_commit_and_dirty_observation(write_task_repo) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo("ale-tasks-demo", tasks=("one",))
    task_path = repository / "tasks/one"
    asset = task_path / "environment/assets/data.txt"
    asset.parent.mkdir()
    asset.write_text("one")
    task = load_tasks(task_path)[0]

    initial = observe_task_assets(task)
    assert initial is not None and initial.commit is None and initial.dirty

    _mark_clean(select_asset_repositories([task_path])[0], "a" * 40)
    clean = asset_status([task_path])[0]
    assert clean.commit == "a" * 40 and not clean.dirty

    (task_path / "instruction.md").write_text("Source-only change.\n")
    assert not asset_status([task_path])[0].dirty

    asset.write_text("changed")
    assert asset_status([task_path])[0].dirty


def test_removing_a_clean_asset_root_is_dirty_until_synchronized(write_task_repo) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo("ale-tasks-demo", tasks=("one",))
    task_path = repository / "tasks/one"
    asset_root = task_path / "tests/assets"
    asset_root.mkdir()
    (asset_root / "expected.json").write_text("{}")
    selection = select_asset_repositories([task_path])[0]
    _mark_clean(selection, "a" * 40)

    shutil.rmtree(asset_root)
    removed = asset_status([task_path])
    assert len(removed) == 1 and removed[0].dirty

    _mark_clean(selection, "b" * 40)
    assert asset_status([task_path]) == ()


def test_old_marker_without_inventory_is_dirty(write_task_repo) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo("ale-tasks-demo", tasks=("one",))
    task_path = repository / "tasks/one"
    asset = task_path / "environment/assets/data.txt"
    asset.parent.mkdir()
    asset.write_text("one")
    state = repository / ".orbit-cache/assets.json"
    state.parent.mkdir()
    state.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "repository": repository.name,
                "tasks": {
                    "tasks/one": {
                        "commit": "a" * 40,
                        "clean_marker_ns": 2**63,
                        "dirty": False,
                    }
                },
            }
        )
    )

    observation = asset_status([task_path])[0]
    assert observation.commit == "a" * 40 and observation.dirty


def test_status_does_not_read_asset_bytes(write_task_repo, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo("ale-tasks-demo", tasks=("one",))
    asset = repository / "tasks/one/solution/assets/reference.bin"
    asset.parent.mkdir()
    asset.write_bytes(b"large")

    original = Path.read_bytes

    def forbidden(path: Path) -> bytes:
        if "assets" in path.parts:
            raise AssertionError("asset bytes were hashed")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", forbidden)
    assert asset_status([repository / "tasks/one"])[0].dirty


def test_no_assets_task_has_no_public_asset_record(write_task_repo) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo("ale-tasks-demo", tasks=("one",))
    assert asset_status([repository / "tasks/one"]) == ()


class _Dataset:
    """A Hugging Face dataset at one commit, served through the Hub's client functions and
    Orbit's read of its Git tree."""

    commit = "c" * 40

    def __init__(self, files: dict[str, str], executables: frozenset[str] = frozenset()) -> None:
        self.files = files
        self.executables = executables
        self.patterns: list[str] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sha = self.commit
        monkeypatch.setattr(
            "huggingface_hub.HfApi",
            lambda *, token: SimpleNamespace(repo_info=lambda *_a, **_k: SimpleNamespace(sha=sha)),
        )
        monkeypatch.setattr("huggingface_hub.snapshot_download", self.download)
        monkeypatch.setattr(
            "orbit.run.asset_git.committed_tree",
            lambda repo_id, commit, task_paths, shared: {
                path: ("100755 " if path in self.executables else "100644 ") + text
                for path, text in self.files.items()
            },
        )

    def download(self, **kwargs: object) -> str:
        self.patterns = list(kwargs["allow_patterns"])  # type: ignore[call-overload]
        local = Path(str(kwargs["local_dir"]))
        for path, text in self.files.items():
            if any(fnmatch.fnmatch(path, pattern) for pattern in self.patterns):
                (local / path).parent.mkdir(parents=True, exist_ok=True)
                (local / path).write_text(text)
        return str(local)


def test_pull_bundled_assets(write_task_repo, monkeypatch, tmp_path):
    from orbit.run.assets import ASSET_BUNDLE, pack_assets

    task = write_task_repo("ale-tasks-demo", tasks=("one",)) / "tasks/one"
    script = tmp_path / "environment/assets/run"
    script.parent.mkdir(parents=True)
    script.write_text("run")
    script.chmod(0o755)
    target = tmp_path / ASSET_BUNDLE
    pack_assets(tmp_path, target)
    dataset = _Dataset({})
    dataset.install(monkeypatch)

    def download(**kwargs):
        folder = Path(kwargs["local_dir"]) / "tasks/one"
        folder.mkdir(parents=True)
        shutil.copyfile(target, folder / ASSET_BUNDLE)

    monkeypatch.setattr("huggingface_hub.snapshot_download", download)
    pull_assets([task])
    local = task / "environment/assets/run"
    assert local.read_text() == "run" and local.stat().st_mode & 0o100
    assert not (task / ASSET_BUNDLE).exists()
    assert not asset_status([task])[0].dirty
    target.write_bytes(target.read_bytes()[:-6])
    with pytest.raises(AssetError):
        pull_assets([task], force=True)
    for name in ["task/instruction.md", "./task/tests/assets/../../other"]:
        with tarfile.open(target, "w:gz") as archive:
            archive.addfile(tarfile.TarInfo(name), io.BytesIO())
        with pytest.raises(AssetError, match="bundle"):
            pull_assets([task], force=True)
    assert local.read_text() == "run"


def _declare_case(task: Path, name: str) -> None:
    edit_task_config(task, {"calibration": [{"name": name, "expect": {"reward": 0.5}}]})
    (task / "calibration" / name).mkdir(parents=True, exist_ok=True)
    (task / "calibration" / name / "solve.sh").write_text("true\n")


def test_pull_replaces_a_case_s_assets_only_with_force_and_only_for_its_cases(
    write_task_repo, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    task = write_task_repo("ale-tasks-demo", tasks=("one",)) / "tasks/one"
    _declare_case(task, "partial")
    local = task / "calibration/partial/assets/local.txt"
    local.parent.mkdir()
    local.write_text("local")
    dataset = _Dataset(
        {
            "tasks/one/calibration/partial/assets/answer.txt": "remote",
            "tasks/one/solution/assets/answer.txt": "reference",
            "tasks/one/calibration/gone/assets/answer.txt": "a case the Task no longer has",
        }
    )
    dataset.install(monkeypatch)

    with pytest.raises(AssetError, match=r"calibration/partial/assets.*--force"):
        pull_assets([task])
    assert local.read_text() == "local"

    pull_assets([task], force=True)
    assert dataset.patterns == [
        "tasks/one/environment/assets/**",
        "tasks/one/tests/assets/**",
        "tasks/one/validation/assets/**",
        "tasks/one/solution/assets/**",
        "tasks/one/calibration/*/assets/**",
        "tasks/one/orbit-assets.tar.gz",
    ]
    assert not local.exists()
    assert (task / "calibration/partial/assets/answer.txt").read_text() == "remote"
    assert (task / "solution/assets/answer.txt").read_text() == "reference"
    assert not (task / "calibration/gone").exists()
    (status,) = asset_status([task])
    assert (status.commit, status.dirty) == (_Dataset.commit, False)

    (task / "calibration/partial/assets/answer.txt").write_text("edited")
    assert asset_status([task])[0].dirty


def test_pull_gives_each_file_the_executable_bits_of_its_commit(
    write_task_repo, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    task = write_task_repo("ale-tasks-demo", tasks=("one",)) / "tasks/one"
    wrapper, data = (task / "environment/assets" / name for name in ("run.sh", "data.txt"))
    dataset = {"tasks/one/environment/assets/run.sh": "#!/bin/sh\n"}
    dataset["tasks/one/environment/assets/data.txt"] = "data"
    _Dataset(dataset, frozenset({"tasks/one/environment/assets/run.sh"})).install(monkeypatch)

    pull_assets([task])
    assert os.access(wrapper, os.X_OK)
    assert not data.stat().st_mode & 0o111
    assert not asset_status([task])[0].dirty

    wrapper.chmod(0o644)
    assert asset_status([task])[0].dirty
    wrapper.chmod(0o755)
    assert not asset_status([task])[0].dirty
    data.chmod(0o755)
    assert asset_status([task])[0].dirty
