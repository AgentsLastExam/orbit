from __future__ import annotations

import fnmatch
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.support import edit_task_config
from typer.testing import CliRunner

from orbit.core.errors import AssetError
from orbit.run.asset_git import (
    AssetCheckpoint,
    check_assets,
    checkpoint_assets,
    comment_asset_pr,
    committed_tree,
    diff_assets,
    materialize_assets,
    publish_assets,
    restore_assets,
    write_record,
)
from orbit.run.assets import (
    asset_status,
    ensure_asset_repository,
    pull_assets,
    push_assets,
    select_asset_repositories,
)
from orbit.run.cli.main import app

pytestmark = pytest.mark.unit


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def asset_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from orbit.run import asset_git

    if shutil.which("git-lfs") is None:
        pytest.skip("git-lfs is required for the local asset Git contract test")
    seed = tmp_path / "hf-seed"
    seed.mkdir()
    git(seed, "init", "-b", "main")
    (seed / ".gitattributes").write_text("# HF initial commit\n")
    git(seed, "add", ".gitattributes")
    git(
        seed, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Initial"
    )
    remote = tmp_path / "hf-assets.git"
    git(tmp_path, "clone", "--bare", str(seed), str(remote))
    original = asset_git._git

    def redirected(root: Path, *args: str, stdin: str | None = None) -> str:
        if args[0] in {"clone", "fetch"}:
            args = tuple(
                str(remote) if value.startswith("https://huggingface.co/") else value
                for value in args
            )
        return original(root, *args, stdin=stdin)

    monkeypatch.setattr(asset_git, "_git", redirected)
    monkeypatch.setattr(
        asset_git,
        "ensure_asset_repository",
        lambda name, collection: (f"agents-last-exam/{name}", "agents-last-exam/assets-123"),
    )
    return remote


def test_bundle_checkpoint_round_trip(write_task_repo, asset_remote, tmp_path, monkeypatch):
    monkeypatch.setattr("orbit.run.asset_git.MAX_LOOSE_FILES", 1)
    repo = write_task_repo(
        "tasks-example", tasks=("one",), asset_roots=("environment/assets", "tests/assets")
    )
    task = repo / "tasks/one"
    first = checkpoint_assets(task, workspace=tmp_path / "job", branch="jobs/one")
    assert (first.workspace / "tasks/one/orbit-assets.tar.gz").is_file()
    (task / "tests/assets/fixture.txt").unlink()
    second = checkpoint_assets(task, workspace=first.workspace, branch="jobs/one")
    assert not (first.workspace / "tasks/one/orbit-assets.tar.gz").exists()
    assert diff_assets(first, second) == ["tests/assets/fixture.txt"]
    restore_assets(task, first)
    assert (task / "tests/assets/fixture.txt").read_text() == "tests/assets"
    restore_assets(task, second)
    assert not (task / "tests/assets/fixture.txt").exists()


def test_checkpoint_restore_and_isolated_task_worktrees(
    write_task_repo, asset_remote: Path, tmp_path: Path
) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo(
        "tasks-example", tasks=("one", "two"), asset_roots=("environment/assets", "tests/assets")
    )
    one, two = (repository / f"tasks/{name}" for name in ("one", "two"))
    first = checkpoint_assets(one, workspace=tmp_path / "assets-one", branch="jobs/one")
    check_assets(one, first)
    assert asset_status([one])[0].commit == first.commit
    assert git(asset_remote, "rev-parse", "main") == first.base_commit
    assert (
        checkpoint_assets(one, workspace=first.workspace, branch="jobs/one").commit == first.commit
    )

    second = checkpoint_assets(two, workspace=tmp_path / "assets-two", branch="jobs/two")
    assert first.workspace != second.workspace
    assert git(first.workspace, "rev-parse", "--git-common-dir") == git(
        second.workspace, "rev-parse", "--git-common-dir"
    )
    (one / "tests/assets/fixture.txt").write_text("changed verifier")
    with pytest.raises(AssetError, match="differ"):
        check_assets(one, first)
    changed = checkpoint_assets(one, workspace=first.workspace, branch="jobs/one")
    assert diff_assets(first, changed) == ["tests/assets/fixture.txt"]
    assert (second.workspace / "tasks/two/tests/assets/fixture.txt").read_text() == "tests/assets"
    assert "tasks/two" not in git(
        first.workspace, "ls-tree", "-r", "--name-only", changed.commit or "HEAD"
    )

    restore_assets(one, first)
    assert (one / "tests/assets/fixture.txt").read_text() == "tests/assets"
    check_assets(one, first)
    destination = tmp_path / "materialized"
    materialize_assets(changed, destination)
    assert (destination / "tests/assets/fixture.txt").read_text() == "changed verifier"
    image_asset = destination / "environment/assets/fixture.txt"
    assert image_asset.read_text() == "environment/assets"
    pointer = git(
        first.workspace, "show", f"{first.commit}:tasks/one/environment/assets/fixture.txt"
    )
    assert pointer.startswith("version https://git-lfs.github.com/spec/v1")


@pytest.mark.parametrize("advance_main", [False, True])
def test_publish_keeps_exact_commit_and_resumes_same_draft(
    write_task_repo,
    asset_remote: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    advance_main: bool,
) -> None:  # type: ignore[no-untyped-def]
    task = write_task_repo("tasks-example", asset_roots=("tests/assets",)) / "tasks/demo"
    checkpoint = checkpoint_assets(task, workspace=tmp_path / "assets", branch="jobs/demo")
    created: list[str] = []
    if advance_main:
        seed = tmp_path / "hf-seed"
        (seed / "other-task.txt").write_text("Another Job published while this one ran")
        git(seed, "add", ".")
        git(
            seed,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "Other Task",
        )
        git(seed, "push", str(asset_remote), "HEAD:main")
    main = git(asset_remote, "rev-parse", "main")

    class Api:
        def __init__(self, *, token: object) -> None:
            self.token = token

        def get_repo_discussions(self, *args: object, **kwargs: object) -> list[object]:
            return []

        def create_pull_request(self, repo: str, title: str, **kwargs: object) -> object:
            created.append(title)
            git(asset_remote, "update-ref", "refs/pr/7", main)
            return SimpleNamespace(num=7)

    monkeypatch.setattr("huggingface_hub.HfApi", Api)
    output = tmp_path / "publication.json"
    result = publish_assets(
        checkpoint, title="Build demo", description="Ready for review", output=output
    )
    assert result["status"] == "published"
    assert git(asset_remote, "rev-parse", "refs/pr/7") == checkpoint.commit
    assert git(asset_remote, "rev-parse", "main") == main
    assert publish_assets(checkpoint, title="Build demo", description="", output=output) == result
    assert created == ["Build demo"]
    assert json.loads(output.read_text())["pr_number"] == 7
    assert list((asset_remote / "lfs/objects").rglob("*"))


def test_empty_assets_cli_stays_offline_and_writes_null_commit(
    write_task_repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    task = write_task_repo() / "tasks/demo"
    (task / "tests/assets").mkdir()
    monkeypatch.setattr(
        "orbit.run.asset_git.ensure_asset_repository",
        lambda *_: pytest.fail("empty task contacted HF"),
    )
    record = tmp_path / "checkpoint.json"
    result = CliRunner().invoke(
        app,
        [
            "assets",
            "checkpoint",
            str(task),
            "--workspace",
            str(tmp_path / "assets"),
            "--branch",
            "jobs/demo",
            "--output",
            str(record),
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(record.read_text())["commit"] is None
    assert (
        CliRunner()
        .invoke(app, ["assets", "check", str(task), "--checkpoint", str(record)])
        .exit_code
        == 0
    )


def test_repository_name_uses_origin_and_main_worktree(write_task_repo, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo("actual-tasks")
    git(repository, "add", ".")
    git(
        repository,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "Tasks",
    )
    linked = tmp_path / "job-uuid"
    git(repository, "worktree", "add", "-b", "jobs/job", str(linked))
    assert select_asset_repositories([linked])[0].repository_name == "actual-tasks"
    git(repository, "remote", "add", "origin", "git@github.com:AgentsLastExam/canonical-tasks.git")
    assert select_asset_repositories([linked])[0].repository_name == "canonical-tasks"


@pytest.mark.parametrize(
    ("configured", "namespace"), [(None, "agents-last-exam"), ("other-team", "other-team")]
)
def test_a_new_dataset_is_gated_before_it_is_public(
    monkeypatch: pytest.MonkeyPatch, configured: str | None, namespace: str
) -> None:
    calls: list[tuple[str, object]] = []

    class Api:
        def __init__(self, *, token: object) -> None:
            calls.append(("token", token))

        def repo_exists(self, repo: str, **kwargs: object) -> bool:
            return False

        def create_repo(self, repo: str, **kwargs: object) -> None:
            calls.append((repo, kwargs))

        def update_repo_settings(self, repo: str, **kwargs: object) -> None:
            calls.append(("settings", kwargs))

        def list_collections(self, **kwargs: object) -> list[object]:
            assert kwargs == {"owner": namespace}
            return [SimpleNamespace(title="assets", slug=f"{namespace}/assets-123")]

        def add_collection_item(self, *args: object, **kwargs: object) -> None:
            calls.append(("collection", args))

    monkeypatch.delenv("ORBIT_ASSETS_COLLECTION", raising=False)
    monkeypatch.setenv("ORBIT_HF_TOKEN", "hf-checkout-token")
    if configured is None:
        monkeypatch.delenv("ORBIT_ASSETS_NAMESPACE", raising=False)
    else:
        monkeypatch.setenv("ORBIT_ASSETS_NAMESPACE", configured)
    monkeypatch.setattr("huggingface_hub.HfApi", Api)
    assert ensure_asset_repository("tasks-example") == (
        f"{namespace}/tasks-example",
        f"{namespace}/assets-123",
    )
    assert calls[:4] == [
        ("token", "hf-checkout-token"),
        (
            f"{namespace}/tasks-example",
            {"repo_type": "dataset", "private": True, "exist_ok": True},
        ),
        ("settings", {"repo_type": "dataset", "gated": "manual"}),
        ("settings", {"repo_type": "dataset", "private": False}),
    ]
    AssetCheckpoint(repo_id=f"{namespace}/demo", task_path="tasks/demo", workspace=Path("/w"))


def test_an_existing_dataset_keeps_its_owner_s_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    changed: list[object] = []

    class Api:
        def __init__(self, *, token: object) -> None:
            pass

        def repo_exists(self, repo: str, **kwargs: object) -> bool:
            return True

        def create_repo(self, repo: str, **kwargs: object) -> None:
            changed.append(repo)

        def update_repo_settings(self, repo: str, **kwargs: object) -> None:
            changed.append(kwargs)

        def list_collections(self, **kwargs: object) -> list[object]:
            return [SimpleNamespace(title="assets", slug="agents-last-exam/assets-123")]

        def add_collection_item(self, *args: object, **kwargs: object) -> None:
            pass

    monkeypatch.delenv("ORBIT_ASSETS_COLLECTION", raising=False)
    monkeypatch.delenv("ORBIT_ASSETS_NAMESPACE", raising=False)
    monkeypatch.setattr("huggingface_hub.HfApi", Api)
    ensure_asset_repository("tasks-example")
    assert changed == []


def test_removed_assets_have_a_deletion_commit(
    write_task_repo, asset_remote: Path, tmp_path: Path
) -> None:  # type: ignore[no-untyped-def]
    task = write_task_repo(asset_roots=("tests/assets",)) / "tasks/demo"
    first = checkpoint_assets(task, workspace=tmp_path / "assets", branch="jobs/demo")
    shutil.rmtree(task / "tests/assets")
    removed = checkpoint_assets(task, workspace=first.workspace, branch="jobs/demo")
    assert removed.commit != first.commit
    assert diff_assets(first, removed) == ["tests/assets/fixture.txt"]
    check_assets(task, removed)
    restore_assets(task, first)
    assert (task / "tests/assets/fixture.txt").read_text() == "tests/assets"


def _declare_case(task: Path, name: str) -> None:
    """Give the Task a calibration case ``name``, as a checkout of a revision with it does."""
    edit_task_config(task, {"calibration": [{"name": name, "expect": {"reward": 0.5}}]})
    (task / "calibration" / name).mkdir(parents=True, exist_ok=True)
    (task / "calibration" / name / "solve.sh").write_text("true\n")


def _remove_case(task: Path, name: str) -> None:
    edit_task_config(task, {"calibration": None})
    shutil.rmtree(task / "calibration" / name)


def test_a_calibration_case_keeps_its_assets_until_the_case_goes(
    write_task_repo, asset_remote: Path, tmp_path: Path
) -> None:  # type: ignore[no-untyped-def]
    task = write_task_repo(asset_roots=("calibration/partial/assets",)) / "tasks/demo"
    _declare_case(task, "partial")
    first = checkpoint_assets(task, workspace=tmp_path / "assets", branch="jobs/demo")
    materialize_assets(first, tmp_path / "materialized")
    asset = "calibration/partial/assets/fixture.txt"
    assert (tmp_path / "materialized" / asset).read_text() == "calibration/partial/assets"

    _remove_case(task, "partial")
    removed = checkpoint_assets(task, workspace=first.workspace, branch="jobs/demo")
    assert diff_assets(first, removed) == [asset]
    check_assets(task, removed)

    # A case's assets come back only into a Task that has the case...
    restore_assets(task, first)
    assert not (task / "calibration/partial").exists()
    assert not asset_status([task])[0].dirty
    # ...and once the case is back, its absent assets make the Task dirty.
    _declare_case(task, "partial")
    assert asset_status([task])[0].dirty
    restore_assets(task, first)
    assert (task / asset).read_text() == "calibration/partial/assets"
    assert not asset_status([task])[0].dirty


def test_push_publishes_each_case_s_assets_and_status_reports_them(
    write_task_repo, asset_remote: Path
) -> None:  # type: ignore[no-untyped-def]
    roots = ("calibration/partial/assets", "solution/assets")
    task = write_task_repo(asset_roots=roots) / "tasks/demo"
    _declare_case(task, "partial")
    (pushed,) = push_assets([task])
    published = git(asset_remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert {f"tasks/demo/{root}/fixture.txt" for root in roots} <= set(published)
    (status,) = asset_status([task])
    assert (status.commit, status.dirty) == (pushed.commit, False)
    (task / "calibration/partial/assets/fixture.txt").write_text("edited")
    assert asset_status([task])[0].dirty


def test_a_push_uploads_files_an_ignore_rule_among_the_assets_names(
    write_task_repo, asset_remote: Path
) -> None:  # type: ignore[no-untyped-def]
    task = write_task_repo(asset_roots=("solution/assets",)) / "tasks/demo"
    output = task / "solution/assets/output"
    output.mkdir()
    (output / ".gitignore").write_text("images.tar\n")
    (output / "images.tar").write_text("part of the recorded output")
    push_assets([task])
    published = git(asset_remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert {
        "tasks/demo/solution/assets/output/.gitignore",
        "tasks/demo/solution/assets/output/images.tar",
    } <= set(published)


def _lfs_object(remote: Path, revision: str, path: str) -> Path:
    """The file the remote's commit holds at ``path``, behind its LFS pointer."""
    oid = git(remote, "show", f"{revision}:{path}").split("oid sha256:", 1)[1].split()[0]
    return remote / "lfs/objects" / oid[:2] / oid[2:4] / oid


def _serve_pulls(remote: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Serve the remote's commits through the Hub client functions a pull calls."""

    def repo_info(*args: object, revision: str, **kwargs: object) -> object:
        return SimpleNamespace(sha=git(remote, "rev-parse", revision))

    def snapshot_download(
        *, revision: str, allow_patterns: list[str], local_dir: Path, **kwargs: object
    ) -> str:
        for path in git(remote, "ls-tree", "-r", "--name-only", revision).splitlines():
            if any(fnmatch.fnmatch(path, pattern) for pattern in allow_patterns):
                target = Path(local_dir) / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(_lfs_object(remote, revision, path), target)
        return str(local_dir)

    monkeypatch.setattr(
        "huggingface_hub.HfApi", lambda *, token: SimpleNamespace(repo_info=repo_info)
    )
    monkeypatch.setattr("huggingface_hub.snapshot_download", snapshot_download)


def test_a_task_pushed_again_after_another_s_push_fast_forwards_main(
    write_task_repo, asset_remote: Path, tmp_path: Path
) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo(tasks=("one", "two"), asset_roots=("tests/assets",))
    one, two = (repository / f"tasks/{name}" for name in ("one", "two"))
    asset = "tests/assets/fixture.txt"
    push_assets([one])
    (second,) = push_assets([two])
    (one / asset).write_text("changed")
    (third,) = push_assets([one])
    assert git(asset_remote, "rev-parse", "main") == third.commit
    assert git(asset_remote, "rev-parse", "main^") == second.commit
    assert _lfs_object(asset_remote, "main", f"tasks/one/{asset}").read_text() == "changed"
    assert _lfs_object(asset_remote, "main", f"tasks/two/{asset}").read_text() == "tests/assets"
    (status,) = asset_status([one])
    assert (status.commit, status.dirty) == (third.commit, False)
    # A Task without changes has nothing to push and keeps its recorded commit.
    assert push_assets([two])[0].commit == second.commit
    assert git(asset_remote, "rev-parse", "main") == third.commit

    # A push that lands after the checkpoint fetched main is rejected, not overwritten...
    (one / asset).write_text("raced")
    workspace = repository / ".orbit-cache/asset-worktrees/tasks/one"
    raced = checkpoint_assets(one, workspace=workspace, branch="manual/tasks/one", onto_main=True)
    (two / asset).write_text("changed too")
    (latest,) = push_assets([two])
    with pytest.raises(AssetError, match="rejected"):
        publish_assets(
            raced, title="", description="", output=tmp_path / "raced.json", target_main=True
        )
    assert git(asset_remote, "rev-parse", "main") == latest.commit
    # ...and pushing again publishes the change on top of the new main.
    push_assets([one])
    assert git(asset_remote, "rev-parse", "main^") == latest.commit
    assert _lfs_object(asset_remote, "main", f"tasks/one/{asset}").read_text() == "raced"


def test_a_task_s_worktrees_hold_only_it_while_its_commits_keep_the_others(
    write_task_repo, asset_remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    """A dataset holds every Task of its repository, so the worktrees that push one Task's
    assets and read them back check out only it and the files directly above it."""
    from orbit.run import asset_git

    repository = write_task_repo(tasks=("one", "two"), asset_roots=("tests/assets",))
    one, two = (repository / f"tasks/{name}" for name in ("one", "two"))
    push_assets([two])
    (pushed,) = push_assets([one])
    workspace = repository / ".orbit-cache/asset-worktrees/tasks/one"
    assert sorted(path.name for path in (workspace / "tasks").iterdir()) == ["one"]
    assert (workspace / ".gitattributes").is_file()
    assert not git(workspace, "status", "--porcelain", "--untracked-files=all")
    assert "tasks/two/tests/assets/fixture.txt" in git(
        asset_remote, "ls-tree", "-r", "--name-only", pushed.commit
    )

    checkpoint = checkpoint_assets(
        one, workspace=workspace, branch="manual/tasks/one", onto_main=True
    )
    # As a workspace made before worktrees were sparse, which Git 2.36 and later would
    # otherwise copy the cone from.
    git(workspace, "sparse-checkout", "disable")
    seen: list[list[str]] = []
    unpack = asset_git.unpack_assets

    def recorded(task: Path) -> None:
        seen.append(sorted(path.name for path in task.parent.iterdir()))
        unpack(task)

    monkeypatch.setattr(asset_git, "unpack_assets", recorded)
    materialize_assets(checkpoint, tmp_path / "materialized")
    assert seen == [["one"]]
    assert (tmp_path / "materialized/tests/assets/fixture.txt").read_text() == "tests/assets"


def test_a_task_s_worktree_that_fails_to_check_out_leaves_nothing_behind(
    write_task_repo, asset_remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    from orbit.run import asset_git

    task = write_task_repo(asset_roots=("tests/assets",)) / "tasks/demo"
    redirected = asset_git._git

    def failing(root: Path, *args: str, stdin: str | None = None) -> str:
        if args[0] == "checkout":
            raise AssetError("git checkout failed: No space left on device")
        return redirected(root, *args, stdin=stdin)

    monkeypatch.setattr(asset_git, "_git", failing)
    with pytest.raises(AssetError, match="No space left"):
        push_assets([task])
    monkeypatch.setattr(asset_git, "_git", redirected)
    (pushed,) = push_assets([task])
    assert git(asset_remote, "rev-parse", "main") == pushed.commit


def test_a_push_never_replaces_newer_assets_of_the_same_task(
    write_task_repo, asset_remote: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    first = write_task_repo(tasks=("one", "two"), asset_roots=("tests/assets",))
    (first / ".gitignore").write_text("**/assets/\n.orbit-cache/\n")
    git(first, "add", "-A")
    git(
        first, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "Tasks"
    )
    asset = "tests/assets/fixture.txt"
    initial = push_assets([first / "tasks"])

    # Another checkout of the same Task repository pulls Task one, changes and pushes it.
    second = tmp_path / "second" / first.name
    git(tmp_path, "clone", "-q", str(first), str(second))
    _serve_pulls(asset_remote, monkeypatch)
    pull_assets([second / "tasks/one"])
    (second / "tasks/one" / asset).write_text("from the second checkout")
    (newer,) = push_assets([second / "tasks/one"])

    # Here Task one is clean at its older commit: pushing the collection skips it.
    (first / "tasks/two" / asset).write_text("two edited")
    pushed = push_assets([first / "tasks"])
    main = git(asset_remote, "rev-parse", "main")
    assert [result.commit for result in pushed] == [initial[0].commit, main]
    assert git(asset_remote, "rev-parse", "main^") == newer.commit
    one = _lfs_object(asset_remote, "main", f"tasks/one/{asset}").read_text()
    assert one == "from the second checkout"
    assert _lfs_object(asset_remote, "main", f"tasks/two/{asset}").read_text() == "two edited"

    # Changing the older copy is refused until it is pulled again.
    (first / "tasks/one" / asset).write_text("edited from the older copy")
    with pytest.raises(AssetError, match=r"newer assets for tasks/one.*pull them first"):
        push_assets([first / "tasks/one"])
    assert git(asset_remote, "rev-parse", "main") == main
    pull_assets([first / "tasks/one"], force=True)
    (first / "tasks/one" / asset).write_text("edited after pulling")
    push_assets([first / "tasks/one"])
    assert git(asset_remote, "rev-parse", "main^") == main


def test_a_push_keeps_a_task_worktree_with_uncommitted_changes(
    write_task_repo, asset_remote: Path
) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo(asset_roots=("tests/assets",))
    task = repository / "tasks/demo"
    (pushed,) = push_assets([task])
    workspace = repository / ".orbit-cache/asset-worktrees/tasks/demo"
    leftover = workspace / "tasks/demo/tests/assets/fixture.txt"
    leftover.write_text("half copied")
    (task / "tests/assets/fixture.txt").write_text("changed")
    with pytest.raises(AssetError, match="uncommitted changes"):
        push_assets([task])
    assert leftover.read_text() == "half copied"
    assert git(asset_remote, "rev-parse", "main") == pushed.commit


def test_committed_entries_are_read_from_the_commit_s_tree(
    write_task_repo, asset_remote: Path
) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo(tasks=("one", "two"), asset_roots=("environment/assets",))
    for name in ("one", "two"):
        wrapper = repository / f"tasks/{name}/environment/assets/run.sh"
        wrapper.write_text("#!/bin/sh\n")
        wrapper.chmod(0o755)
    push_assets([repository / "tasks"])
    commit = git(asset_remote, "rev-parse", "main")
    assert {
        path
        for path, entry in committed_tree(
            "agents-last-exam/tasks-example", commit, ["tasks/one"], []
        ).items()
        if entry.startswith("100755 ")
    } == {"tasks/one/environment/assets/run.sh"}


def test_checkpoint_rejects_unsafe_task_path(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="relative"):
        AssetCheckpoint(repo_id="agents-last-exam/demo", task_path="../escape", workspace=tmp_path)


def test_partial_task_checkpoint_does_not_require_a_valid_manifest(
    write_task_repo,
    asset_remote: Path,
    tmp_path: Path,
) -> None:  # type: ignore[no-untyped-def]
    repository = write_task_repo(asset_roots=("tests/assets",))
    task = repository / "tasks/demo"
    (task / "task.toml").write_text("invalid = [")
    checkpoint = checkpoint_assets(task, workspace=tmp_path / "assets", branch="jobs/demo")
    check_assets(task, checkpoint)
    executable = task / "tests/assets/fixture.txt"
    executable.chmod(0o755)
    with pytest.raises(AssetError, match="differ"):
        check_assets(task, checkpoint)
    executable_checkpoint = checkpoint_assets(
        task, workspace=checkpoint.workspace, branch="jobs/demo"
    )
    assert executable_checkpoint.commit != checkpoint.commit
    assert diff_assets(checkpoint, executable_checkpoint) == ["tests/assets/fixture.txt"]
    restore_assets(task, checkpoint)
    assert not executable.stat().st_mode & 0o111
    missing = checkpoint_assets(
        repository / "tasks/not-created",
        workspace=tmp_path / "missing-assets",
        branch="jobs/missing",
    )
    assert missing.commit is None
    check_assets(repository / "tasks/not-created", missing)


def test_checkpoint_rejects_symlinked_stages_before_any_upload(
    write_task_repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # type: ignore[no-untyped-def]
    task = write_task_repo() / "tasks/demo"
    outside = tmp_path / "private-data"
    (outside / "assets").mkdir(parents=True)
    (outside / "assets/secret.txt").write_text("must remain outside")
    shutil.rmtree(task / "environment")
    (task / "environment").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(
        "orbit.run.asset_git.ensure_asset_repository",
        lambda *_: pytest.fail("unsafe Task contacted HF"),
    )
    with pytest.raises(AssetError, match="real directory"):
        checkpoint_assets(task, workspace=tmp_path / "assets", branch="jobs/demo")
    assert (outside / "assets/secret.txt").read_text() == "must remain outside"


def test_a_git_repository_among_the_assets_is_refused_before_any_upload(
    write_task_repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # type: ignore[no-untyped-def]
    task = write_task_repo(asset_roots=("solution/assets",)) / "tasks/demo"
    history = task / "solution/assets/output/.history/.git"
    history.mkdir(parents=True)
    (history / "HEAD").write_text("ref: refs/heads/master\n")
    monkeypatch.setattr(
        "orbit.run.asset_git.ensure_asset_repository",
        lambda *_: pytest.fail("a Task holding a Git repository contacted HF"),
    )
    with pytest.raises(AssetError, match="Git repository"):
        checkpoint_assets(task, workspace=tmp_path / "assets", branch="jobs/demo")


def test_publication_retry_does_not_overwrite_an_updated_pr(
    write_task_repo,
    asset_remote: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # type: ignore[no-untyped-def]
    from orbit.run import asset_git

    task = write_task_repo(asset_roots=("tests/assets",)) / "tasks/demo"
    checkpoint = checkpoint_assets(task, workspace=tmp_path / "assets", branch="jobs/demo")
    original = asset_git._git

    class Api:
        def __init__(self, *, token: object) -> None:
            self.token = token

        def get_repo_discussions(self, *args: object, **kwargs: object) -> list[object]:
            return []

        def create_pull_request(self, *args: object, **kwargs: object) -> object:
            git(asset_remote, "update-ref", "refs/pr/8", checkpoint.base_commit or "main")
            return SimpleNamespace(num=8)

    def fail_push(root: Path, *args: str) -> str:
        if args[0] == "push":
            raise AssetError("network interrupted")
        return original(root, *args)

    monkeypatch.setattr("huggingface_hub.HfApi", Api)
    monkeypatch.setattr(asset_git, "_git", fail_push)
    output = tmp_path / "publication.json"
    with pytest.raises(AssetError, match="network interrupted"):
        publish_assets(checkpoint, title="Build demo", description="", output=output)
    assert json.loads(output.read_text())["status"] == "pending"
    seed = tmp_path / "hf-seed"
    (seed / "human-edit.txt").write_text("An administrator changed this PR")
    git(seed, "add", ".")
    git(
        seed,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "Review edit",
    )
    git(seed, "push", str(asset_remote), "HEAD:refs/pr/8")
    human_commit = git(asset_remote, "rev-parse", "refs/pr/8")
    monkeypatch.setattr(asset_git, "_git", original)
    with pytest.raises(AssetError, match="stale info"):
        publish_assets(checkpoint, title="Build demo", description="", output=output)
    assert git(asset_remote, "rev-parse", "refs/pr/8") == human_commit


def test_pr_cross_link_preserves_body_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from huggingface_hub.community import DiscussionComment

    checkpoint = AssetCheckpoint(
        repo_id="agents-last-exam/tasks-example",
        task_path="tasks/demo",
        workspace=tmp_path,
        commit="a" * 40,
    )
    publication = tmp_path / "publication.json"
    write_record(
        publication, {"repo_id": checkpoint.repo_id, "commit": checkpoint.commit, "pr_number": 9}
    )
    comment = DiscussionComment(
        id="body",
        type="comment",
        created_at=datetime.now(UTC),
        author="builder",
        _event={},
        content="Task build evidence",
        edited=False,
        hidden=False,
    )
    updates: list[str] = []

    class Api:
        def __init__(self, *, token: object) -> None:
            self.token = token

        def get_discussion_details(self, *args: object, **kwargs: object) -> object:
            return SimpleNamespace(events=[comment])

        def edit_discussion_comment(
            self, repo: str, number: int, comment_id: str, body: str, **kwargs: object
        ) -> None:
            updates.append(body)
            comment.content = body

    monkeypatch.setattr("huggingface_hub.HfApi", Api)
    message = "Source PR: https://github.com/AgentsLastExam/tasks-example/pull/1"
    comment_asset_pr(checkpoint, publication, message)
    comment_asset_pr(checkpoint, publication, message)
    assert updates == ["Task build evidence\n\n" + message]


def test_an_exported_git_dir_is_left_untouched(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    # `git rebase --exec` and Git hooks run this suite with GIT_DIR naming their repository.
    caller = tmp_path / "caller"
    subprocess.run(["git", "init", "-q", str(caller)], check=True)

    def snapshot() -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in caller.rglob("*") if path.is_file()}

    before = snapshot()
    module = request.node.path
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--basetemp={tmp_path / 'run'}",
            f"{module}::{test_checkpoint_restore_and_isolated_task_worktrees.__name__}",
            f"{module}::{test_repository_name_uses_origin_and_main_worktree.__name__}",
        ],
        cwd=request.config.rootpath,
        env={**os.environ, "GIT_DIR": str(caller / ".git")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout
    assert snapshot() == before


def test_refresh_changes_only_consumers(
    write_task_repo, asset_remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    repo = write_task_repo(tasks=("one", "two"), asset_roots=("tests/assets",))
    one, two = [repo / "tasks" / name for name in ("one", "two")]
    _serve_pulls(asset_remote, monkeypatch)
    push_assets([one, two])
    pull_assets([repo], force=True)
    old = asset_status([two])[0]
    unchanged = two / "tests/assets/fixture.txt"
    inode = unchanged.stat().st_ino
    (one / "tests/assets/fixture.txt").write_text("changed")
    push_assets([one])
    pull_assets([repo], force=True)
    new = asset_status([two])[0]
    assert old.digest and old.digest == new.digest
    assert old.commit != new.commit
    assert unchanged.stat().st_ino == inode


def test_shared_cache_tracks_contents(
    write_task_repo, asset_remote: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    repo = write_task_repo(
        tasks=("one", "two"),
        config={"environment": {"mounts": [{"source": "shared/train", "target": "/data"}]}},
    )
    train = repo / "shared/train"
    train.mkdir(parents=True)
    (train / "sample").write_text("original")
    _serve_pulls(asset_remote, monkeypatch)
    push_assets([repo])
    (repo / "shared").rename(repo / "backup")
    pull_assets([repo], force=True)
    before = asset_status([repo])
    assert len(before) == 2 and all(a.digest and not a.dirty for a in before)
    cache = repo / ".orbit-cache/shared"
    (file,) = cache.glob("*/sample")
    assert file.read_text() == "original"
    other = repo.parent / "other" / repo.name
    other.mkdir(parents=True)
    git(other, "init", "-q")
    shutil.copytree(repo / "tasks", other / "tasks")
    pull_assets([other])
    (repo / "backup").rename(repo / "shared")
    (train / "sample").write_text("different")
    push_assets([repo])
    (repo / "shared").rename(repo / "backup")
    pull_assets([repo], force=True)
    assert all(a.digest != b.digest for a, b in zip(asset_status([repo]), before, strict=True))
    (new,) = set(cache.glob("*/sample")) - {file}
    assert new.read_text() == "different"
    shutil.copytree(repo / "backup", other / "shared")
    (other / "shared/train/sample").write_text("stale edit")
    with pytest.raises(AssetError, match="Pull shared/train"):
        push_assets([other])
    assert _lfs_object(asset_remote, "main", "shared/train/sample").read_text() == "different"
    new.write_text("corrupt")
    assert all(a.dirty for a in asset_status([repo]))
    with pytest.raises(AssetError, match="cache modified"):
        pull_assets([repo], force=True)
