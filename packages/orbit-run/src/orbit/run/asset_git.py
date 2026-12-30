"""Local Git/LFS checkpoints and publication of the same commits to Hugging Face."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from orbit.core.errors import AssetError, TaskDefinitionError
from orbit.core.task import CALIBRATION_DIR, TaskAssetObservation
from orbit.run.assets import (
    ASSET_BUNDLE,
    ASSET_ROOTS,
    MAX_LOOSE_FILES,
    AssetLocation,
    AssetRepositorySelection,
    _asset_inventory,
    _check_shared_cache,
    _install_shared,
    _mark_clean,
    _read_state,
    _regular_files,
    _replace_selected_assets,
    _repository_lock,
    _shared_dirs,
    _shared_inventory,
    _tree_key,
    asset_repo_id,
    asset_roots,
    ensure_asset_repository,
    observe_task_assets,
    pack_assets,
    unpack_assets,
    validate_asset_paths,
)
from orbit.run.secrets import hf_token
from orbit.run.tasksets.manifest import TaskFolder, load_tasks


class AssetCheckpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    repo_id: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
    collection_slug: str | None = None
    task_path: str
    shared: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    workspace: Path
    commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")
    base_commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")

    # --- validation ---
    @field_validator("shared")
    @classmethod
    def _shared_names(cls, names: tuple[str, ...]) -> tuple[str, ...]:
        from orbit.core.taskspec import AssetMount

        for name in names:
            if not name.startswith("shared/"):
                raise ValueError("Expected shared/<name>")
            AssetMount(source=name, target="/data")
        return names

    @field_validator("task_path")
    @classmethod
    def _relative_task(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError("task_path must be a non-empty relative path")
        return value


def read_checkpoint(path: Path) -> AssetCheckpoint:
    try:
        return AssetCheckpoint.model_validate_json(path.read_text())
    except (OSError, ValueError) as exc:
        raise AssetError(f"invalid asset checkpoint {path}: {exc}") from exc


def write_record(path: Path, value: BaseModel | dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        value.model_dump_json(indent=2)
        if isinstance(value, BaseModel)
        else json.dumps(value, indent=2)
    )
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text + "\n")
    temporary.replace(path)


def _git(root: Path, *args: str, stdin: str | None = None) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"}
    token = hf_token()
    if token:
        index = int(env.get("GIT_CONFIG_COUNT", "0"))
        env.update(
            {
                "GIT_CONFIG_COUNT": str(index + 1),
                f"GIT_CONFIG_KEY_{index}": "http.https://huggingface.co/.extraheader",
                f"GIT_CONFIG_VALUE_{index}": "Authorization: Basic "
                + base64.b64encode(f"hf_user:{token}".encode()).decode(),
            }
        )
    try:
        process = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            env=env,
            input=stdin,
            check=False,
        )
    except OSError as exc:
        raise AssetError(f"could not run Git: {exc}") from exc
    if process.returncode:
        detail = process.stderr.strip()
        if token:
            detail = detail.replace(token, "[redacted]")
        raise AssetError(f"git {args[0]} failed: {detail}")
    return process.stdout.strip()


def _selection(task: Path) -> AssetRepositorySelection:
    validate_asset_paths(task)
    # Checkpoints also save partial Tasks while their manifest is being edited.
    try:
        tasks = load_tasks(task) if (task / "task.toml").is_file() else []
    except TaskDefinitionError:
        tasks = []
    location = AssetLocation(TaskFolder(task), tasks[0].spec.shared_assets if tasks else ())
    source = location.source
    if not source.repository_root or not source.repository_name:
        raise AssetError("asset checkpoint operations require a Task path inside a Git repository")
    return AssetRepositorySelection(source.repository_name, source.repository_root, (location,))


def _paths(task_path: str) -> list[str]:
    """Pathspecs covering every asset root of the Task at ``task_path`` in the dataset.

    ``git ls-tree`` matches no wildcard, so the calibration cases' roots are covered by the
    directory above them, which the dataset fills with nothing else.
    """
    return [
        *(f"{task_path}/{root}" for root in ASSET_ROOTS),
        f"{task_path}/{CALIBRATION_DIR}",
        f"{task_path}/{ASSET_BUNDLE}",
    ]


def _dataset_url(repo_id: str) -> str:
    return f"https://huggingface.co/datasets/{repo_id}"


def _add_worktree(
    dataset: Path,
    root: Path,
    task_path: str,
    commit: str,
    shared: Sequence[str],
    *,
    branch: str | None = None,
) -> None:
    """Add ``root``, a worktree at ``commit`` of the dataset whose clone or worktree is
    ``dataset``, on a new ``branch`` or detached, that checks out only the Task at
    ``task_path``, its shared inputs and, as Git's cone mode does, the files directly above it,
    such as
    ``.gitattributes``.

    The dataset holds every Task of its repository; checking out and removing all of them
    would cost what they all hold. The others stay in the index, so a commit keeps them.
    Git 2.34, which Ubuntu 22.04 ships, has no ``set --cone``, so ``init --cone`` sets the
    mode; ``set --stdin`` reads the C-quoted path literally, so a folder name with ``[``,
    which newer Git refuses as an argument, or a leading ``"`` stays a name. Before Git
    2.36, ``init`` rewrites the clone's shared configuration, as deleting a branch does,
    hence the lock. A worktree that fails to set up is removed with its branch.
    """
    common = Path(_git(dataset, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    start = ("-b", branch) if branch else ("--detach",)
    _git(dataset, "worktree", "add", "--no-checkout", *start, str(root), commit)
    paths = "".join(json.dumps(path, ensure_ascii=False) + "\n" for path in (task_path, *shared))
    try:
        with _repository_lock(common, exclusive=True):
            _git(root, "sparse-checkout", "init", "--cone")
            _git(root, "sparse-checkout", "set", "--stdin", stdin=paths)
        _git(root, "checkout", "--quiet")
    except BaseException:
        with _repository_lock(common, exclusive=True):
            with suppress(AssetError):
                _git(dataset, "worktree", "remove", "--force", str(root))
            if branch:
                with suppress(AssetError):
                    _git(dataset, "branch", "--delete", "--force", branch)
        raise


def _tree(
    root: Path, commit: str, task_paths: Sequence[str], shared: Sequence[str]
) -> dict[str, str]:
    """Path to mode and blob id, including LFS pointer blobs. No payload reads."""
    entries = _git(
        root,
        "ls-tree",
        "-rz",
        commit,
        "--",
        *(path for task in task_paths for path in _paths(task)),
        *shared,
    )
    return {
        path: info
        for entry in entries.split("\0")
        if entry
        for info, path in [entry.split("\t", 1)]
    }


def committed_tree(
    repo_id: str, commit: str, task_paths: Sequence[str], shared: Sequence[str]
) -> dict[str, str]:
    """The Hub reports no executable mode. Fetch only Git trees once per selection."""
    with tempfile.TemporaryDirectory(prefix="orbit-assets-tree-") as directory:
        root = Path(directory)
        _git(root, "init", "--quiet", "--bare")
        _git(
            root,
            "fetch",
            "--quiet",
            "--depth=1",
            "--filter=blob:none",
            _dataset_url(repo_id),
            commit,
        )
        return _tree(root, commit, task_paths, shared)


def _metadata(workspace: Path) -> Path:
    return Path(_git(workspace, "rev-parse", "--absolute-git-dir")) / "orbit-assets.json"


def _require_committed(workspace: Path) -> None:
    if _git(workspace, "status", "--porcelain", "--untracked-files=all"):
        raise AssetError("asset workspace contains uncommitted changes")


def _changed(
    workspace: Path, before: str | None, after: str, task_path: str, shared: Sequence[str] = ()
) -> bool:
    """Whether the Task's assets differ between two commits; ``None`` is a commit without any."""
    if before is None:
        return bool(
            _git(
                workspace, "ls-tree", "-r", "--name-only", after, "--", *_paths(task_path), *shared
            )
        )
    return bool(
        _git(workspace, "diff", "--name-only", before, after, "--", *_paths(task_path), *shared)
    )


def _changed_since_main(
    workspace: Path,
    task_path: str,
    observation: TaskAssetObservation | None,
    main: str,
    shared: Sequence[str] = (),
) -> bool:
    """Whether the Task has asset changes ``main`` lacks: local edits, or a recorded commit
    that ``main`` does not hold.

    The Task's base is where its recorded commit meets ``main``. If ``main`` changed the
    Task's assets since then, pushing its changes would replace newer assets, so it is
    refused; without changes there is nothing to push, whatever ``main`` holds.
    """
    recorded = observation.commit if observation else None
    base = None
    if recorded:
        try:
            _git(workspace, "cat-file", "-e", f"{recorded}^{{commit}}")
        except AssetError:
            _git(workspace, "fetch", "--quiet", "origin", recorded)
        base = _git(workspace, "merge-base", recorded, main)
    changed = bool(observation and observation.dirty) or (
        recorded is not None and _changed(workspace, base, recorded, task_path, shared)
    )
    if changed and _changed(workspace, base, main, task_path):
        raise AssetError(
            f"the dataset's main has newer assets for {task_path} than this checkout pulled; "
            "pull them first"
        )
    return changed


def _initialize(
    selection: AssetRepositorySelection,
    workspace: Path,
    branch: str,
    collection: str | None,
    *,
    onto_main: bool,
) -> AssetCheckpoint:
    root = selection.repository_root
    common = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    repository = common / "orbit-assets/repository"
    with _repository_lock(common, exclusive=True):
        if workspace.exists():
            checkpoint = read_checkpoint(_metadata(workspace))
            repo_id = asset_repo_id(selection.repository_name)
            if (
                checkpoint.task_path != selection.tasks[0].source.task_relative_path
                or checkpoint.repo_id != repo_id
            ):
                raise AssetError("asset workspace belongs to a different Task repository or Task")
            if _git(workspace, "branch", "--show-current") != branch:
                raise AssetError("asset workspace is on a different Job branch")
            if not onto_main:
                return checkpoint
            # The checkpoint copies the Task's asset roots in full, so the workspace's own
            # history holds nothing to keep; starting from the current main lets the push
            # fast-forward it.
            _git(workspace, "fetch", "origin", "main")
            base = _git(workspace, "rev-parse", "refs/remotes/origin/main")
            with _repository_lock(workspace, exclusive=True):
                _require_committed(workspace)
                _git(workspace, "reset", "--quiet", "--hard", base)
            checkpoint = checkpoint.model_copy(update={"base_commit": base, "commit": base})
            write_record(_metadata(workspace), checkpoint)
            return checkpoint
        _git(root, "check-ref-format", "--branch", branch)
        repo_id, slug = ensure_asset_repository(selection.repository_name, collection)
        repository.parent.mkdir(parents=True, exist_ok=True)
        if not repository.exists():
            _git(
                root,
                "clone",
                "--no-checkout",
                _dataset_url(repo_id),
                str(repository),
            )
            _git(repository, "lfs", "install", "--local")
            excludes = repository / ".git/info/exclude"
            excludes.write_text(excludes.read_text() + "\n.orbit-cache/\n")
        else:
            _git(repository, "fetch", "origin", "main")
        base = _git(repository, "rev-parse", "refs/remotes/origin/main")
        workspace.parent.mkdir(parents=True, exist_ok=True)
        task_path = selection.tasks[0].source.task_relative_path or ""
        _add_worktree(
            repository, workspace, task_path, base, selection.tasks[0].shared, branch=branch
        )
        checkpoint = AssetCheckpoint(
            repo_id=repo_id,
            collection_slug=slug,
            task_path=task_path,
            workspace=workspace,
            base_commit=base,
            commit=base,
        )
        write_record(_metadata(workspace), checkpoint)
        return checkpoint


def checkpoint_assets(
    task: Path,
    *,
    workspace: Path,
    branch: str,
    collection: str | None = None,
    onto_main: bool = False,
) -> AssetCheckpoint:
    """Commit the Task's assets in ``workspace``, a worktree on ``branch`` of the dataset.

    A new workspace starts from the dataset's current ``main``; an existing one keeps its
    branch, unless ``onto_main`` moves it to the current ``main`` first. With ``onto_main``,
    a Task without changes ``main`` lacks keeps its recorded commit, as both base and
    commit, and one whose assets ``main`` changed since it was pulled is refused.
    """
    selection = _selection(task)
    task = selection.tasks[0].folder.root
    workspace = workspace.expanduser().resolve()
    if workspace.is_relative_to(task):
        raise AssetError("the asset worktree must be outside the Task folder")
    location = selection.tasks[0]
    markers = _read_state(selection.repository_root, selection.repository_name)["tasks"]
    assert isinstance(markers, dict)
    dirs = _shared_dirs(
        selection.repository_root,
        location.shared,
        markers.get(location.source.task_relative_path, {}),
    )
    for name, folder in dirs.items():
        if folder != selection.repository_root / name:
            _check_shared_cache(name, folder)
    shared_inventory = _shared_inventory(dirs)
    inventory = _asset_inventory(location)
    observation = observe_task_assets(selection.tasks[0])
    if (
        not dirs
        and not any(item["type"] == "file" for item in inventory)
        and not workspace.exists()
        and (observation is None or observation.commit is None)
    ):
        return AssetCheckpoint(
            repo_id=asset_repo_id(selection.repository_name),
            task_path=selection.tasks[0].source.task_relative_path or "",
            workspace=workspace,
        )
    checkpoint = _initialize(selection, workspace, branch, collection, onto_main=onto_main)
    checkpoint = checkpoint.model_copy(update={"shared": location.shared})
    with _repository_lock(workspace, exclusive=True):
        _require_committed(workspace)
        observation = observe_task_assets(selection.tasks[0])
        head = _git(workspace, "rev-parse", "HEAD")
        if onto_main:
            if not _changed_since_main(
                workspace,
                checkpoint.task_path,
                observation,
                head,
                location.shared,
            ):
                recorded = observation.commit if observation else None
                return checkpoint.model_copy(update={"commit": recorded, "base_commit": recorded})
        elif observation and not observation.dirty and observation.commit == head:
            return checkpoint.model_copy(update={"commit": head})
        destination = workspace / checkpoint.task_path
        validate_asset_paths(destination)
        destination.mkdir(parents=True, exist_ok=True)
        bundle = destination / ASSET_BUNDLE
        bundle.unlink(missing_ok=True)
        packed = sum(item["type"] == "file" for item in inventory) > MAX_LOOSE_FILES
        # A case's assets the Task no longer has go, as a fixed root's do.
        for root in sorted({*asset_roots(task), *asset_roots(destination)}):
            source = task / root
            target = destination / root
            shutil.rmtree(target, ignore_errors=True)
            if not packed and source.is_dir():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(source, target)
        if packed:
            destination.mkdir(parents=True, exist_ok=True)
            pack_assets(task, bundle)
        changed_shared = []
        for name, folder in dirs.items():
            if folder != selection.repository_root / name:
                continue
            if not any(_regular_files(folder)):
                raise AssetError(f"Empty shared input {name}")
            dest = workspace / name
            if dest.resolve() != dest:
                raise AssetError(f"Invalid shared directory {name}")
            shutil.rmtree(dest, ignore_errors=True)
            shutil.copytree(folder, dest)
            changed_shared.append(name)
        attributes = workspace / ".gitattributes"
        existing = attributes.read_text() if attributes.exists() else ""
        rule = "**/assets/** filter=lfs diff=lfs merge=lfs -text"
        if rule not in existing.splitlines():
            existing = existing.rstrip("\n") + "\n" + rule + "\n"
        shared_rule = "shared/** filter=lfs diff=lfs merge=lfs -text"
        if changed_shared and shared_rule not in existing.splitlines():
            existing += shared_rule + "\n"
        bundle_rule = f"{ASSET_BUNDLE} filter=lfs diff=lfs merge=lfs -text"
        if packed and bundle_rule not in existing.splitlines():
            existing += bundle_rule + "\n"
        attributes.write_text(existing)
        # Forced, so that no ignore rule, such as a .gitignore among the assets, drops a file.
        _git(
            workspace,
            "add",
            "-A",
            "--force",
            "--",
            ".gitattributes",
            checkpoint.task_path,
            *changed_shared,
        )
        if onto_main and changed_shared:
            # Another Task in the same push may have published identical shared data.
            # Refuse only a replacement that would lose a change since our last pull.
            recorded = observation.commit if observation else None
            base = _git(workspace, "merge-base", recorded, head) if recorded else None
            for name in changed_shared:
                if not _git(workspace, "diff", "--cached", "--name-only", "--", name):
                    continue
                newer = (
                    _git(workspace, "diff", "--name-only", base, head, "--", name)
                    if base
                    else _git(workspace, "ls-tree", "-d", head, "--", name)
                )
                if newer:
                    # This private staging worktree was clean before we copied any files.
                    _git(workspace, "reset", "--hard", head)
                    raise AssetError(f"Pull {name} before replacing its published contents")
        if _git(workspace, "diff", "--cached", "--name-only"):
            _git(
                workspace,
                "-c",
                "user.name=Orbit",
                "-c",
                "user.email=orbit@agents-last-exam.org",
                "commit",
                "-m",
                f"Update {checkpoint.task_path} assets",
            )
        commit = _git(workspace, "rev-parse", "HEAD")
        if checkpoint.base_commit and not _git(
            workspace,
            "diff",
            "--name-only",
            checkpoint.base_commit,
            commit,
            "--",
            *_paths(checkpoint.task_path),
            *checkpoint.shared,
        ):
            commit = checkpoint.base_commit
        tree = _tree(workspace, commit, [checkpoint.task_path], checkpoint.shared)
        for name, folder in dirs.items():
            if folder != selection.repository_root / name and folder.name != _tree_key(tree, name):
                raise AssetError(f"Refresh {name} before committing this Task")
        if (
            _asset_inventory(selection.tasks[0]) != inventory
            or _shared_inventory(dirs) != shared_inventory
        ):
            raise AssetError(
                "Task assets changed while saving their checkpoint; retry after editing stops"
            )
        with _repository_lock(selection.repository_root, exclusive=True):
            _mark_clean(selection, commit, tree=tree)
        result = checkpoint.model_copy(update={"commit": commit})
        write_record(_metadata(workspace), result)
        return result


def check_assets(task: Path, checkpoint: AssetCheckpoint) -> None:
    selection = _selection(task)
    repo_id = asset_repo_id(selection.repository_name)
    if (
        checkpoint.task_path != selection.tasks[0].source.task_relative_path
        or checkpoint.repo_id != repo_id
    ):
        raise AssetError("asset checkpoint belongs to a different Task")
    if checkpoint.commit is None and not any(
        item["type"] == "file" for item in _asset_inventory(selection.tasks[0])
    ):
        return
    observation = observe_task_assets(selection.tasks[0])
    if observation and (observation.dirty or observation.commit != checkpoint.commit):
        raise AssetError("Task assets differ from the accepted checkpoint")
    if (
        not observation
        and checkpoint.commit
        and _git(
            checkpoint.workspace,
            "ls-tree",
            "-r",
            "--name-only",
            checkpoint.commit,
            "--",
            *_paths(checkpoint.task_path),
            *checkpoint.shared,
        )
    ):
        raise AssetError("Task assets are missing from the working copy")


@contextmanager
def _materialized(checkpoint: AssetCheckpoint) -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="orbit-assets-") as directory:
        root = Path(directory) / "tree"
        if checkpoint.commit is None:
            root.mkdir()
            yield root
            return
        _add_worktree(
            checkpoint.workspace, root, checkpoint.task_path, checkpoint.commit, checkpoint.shared
        )
        try:
            paths = [*_paths(checkpoint.task_path), *checkpoint.shared]
            _git(root, "lfs", "checkout", *paths)
            include = ",".join(
                path if path.endswith("/" + ASSET_BUNDLE) else path + "/**" for path in paths
            )
            if any(
                line.split(maxsplit=2)[1] == "-"
                for line in _git(root, "lfs", "ls-files", f"--include={include}").splitlines()
            ):
                _git(root, "lfs", "pull", "origin", f"--include={include}")
            if any(
                line.split(maxsplit=2)[1] == "-"
                for line in _git(root, "lfs", "ls-files", f"--include={include}").splitlines()
            ):
                raise AssetError("asset checkpoint has missing LFS objects")
            unpack_assets(root / checkpoint.task_path)
            yield root
        finally:
            _git(checkpoint.workspace, "worktree", "remove", "--force", str(root))


def materialize_assets(checkpoint: AssetCheckpoint, output: Path) -> None:
    if output.exists() and any(output.iterdir()):
        raise AssetError("asset materialization output must be empty")
    output.mkdir(parents=True, exist_ok=True)
    with _materialized(checkpoint) as root:
        validate_asset_paths(root / checkpoint.task_path)
        for name in checkpoint.shared:
            shutil.copytree(root / name, output / name)
        for relative in asset_roots(root / checkpoint.task_path):
            source = root / checkpoint.task_path / relative
            if source.exists():
                list(_regular_files(source))
                (output / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(source, output / relative)


def restore_assets(task: Path, checkpoint: AssetCheckpoint) -> None:
    selection = _selection(task)
    repo_id = asset_repo_id(selection.repository_name)
    if (
        checkpoint.task_path != selection.tasks[0].source.task_relative_path
        or checkpoint.repo_id != repo_id
    ):
        raise AssetError("asset checkpoint belongs to a different Task")
    with (
        _materialized(checkpoint) as root,
        _repository_lock(selection.repository_root, exclusive=True),
    ):
        tree = (
            _tree(root, "HEAD", [checkpoint.task_path], checkpoint.shared)
            if checkpoint.commit
            else {}
        )
        for name in selection.tasks[0].shared:
            path = selection.repository_root / name
            if path.exists():
                raise AssetError(f"Move local {name} aside before restoring shared assets")
            cache = selection.repository_root / ".orbit-cache/shared" / _tree_key(tree, name)
            with _repository_lock(cache.parent / ".locks" / cache.name, exclusive=True):
                if not _check_shared_cache(name, cache):
                    with tempfile.TemporaryDirectory(dir=cache.parent) as tmp:
                        source = Path(tmp) / "data"
                        shutil.move(root / name, source)
                        _install_shared(name, source, cache)
        _replace_selected_assets(selection, root, checkpoint.commit or "", tree)


def _file_signatures(checkpoint: AssetCheckpoint) -> dict[str, tuple[bytes, bool]]:
    with _materialized(checkpoint) as root:
        task = root / checkpoint.task_path
        files = {}
        for name in checkpoint.shared:
            for path in _regular_files(root / name):
                with path.open("rb") as stream:
                    files[path.relative_to(root).as_posix()] = (
                        hashlib.file_digest(stream, "sha256").digest(),
                        bool(path.stat().st_mode & 0o100),
                    )
        for relative in asset_roots(task):
            for path in _regular_files(task / relative):
                with path.open("rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").digest()
                files[path.relative_to(task).as_posix()] = (
                    digest,
                    bool(path.stat().st_mode & 0o100),
                )
        return files


def diff_assets(before: AssetCheckpoint, after: AssetCheckpoint) -> list[str]:
    if (before.repo_id, before.task_path) != (after.repo_id, after.task_path):
        raise AssetError("asset checkpoints refer to different Tasks")
    if before.commit == after.commit:
        return []
    checkpoint = after if after.commit else before
    if before.commit is None or after.commit is None:
        paths = _git(
            checkpoint.workspace,
            "ls-tree",
            "-rz",
            "--name-only",
            checkpoint.commit or "HEAD",
            "--",
            *_paths(checkpoint.task_path),
            *checkpoint.shared,
        )
    else:
        paths = _git(
            checkpoint.workspace,
            "diff",
            "--name-only",
            "-z",
            before.commit,
            after.commit,
            "--",
            *_paths(checkpoint.task_path),
            *checkpoint.shared,
        )
    if f"{checkpoint.task_path}/{ASSET_BUNDLE}" in paths.split("\0"):
        old, new = _file_signatures(before), _file_signatures(after)
        return sorted(path for path in old.keys() | new.keys() if old.get(path) != new.get(path))
    return sorted(
        path.removeprefix(checkpoint.task_path + "/") for path in paths.split("\0") if path
    )


def publish_assets(
    checkpoint: AssetCheckpoint,
    *,
    title: str,
    description: str,
    output: Path,
    target_main: bool = False,
) -> dict[str, object]:
    from huggingface_hub import HfApi
    from huggingface_hub.community import DiscussionComment

    result: dict[str, object] = {
        "repo_id": checkpoint.repo_id,
        "commit": checkpoint.commit,
        "pr_number": None,
        "pr_url": None,
        "status": "no_assets",
    }
    if checkpoint.commit is None:
        write_record(output, result)
        return result
    base = checkpoint.base_commit
    if base and not _git(
        checkpoint.workspace,
        "diff",
        "--name-only",
        base,
        checkpoint.commit,
        "--",
        *_paths(checkpoint.task_path),
        *checkpoint.shared,
    ):
        result["status"] = "unchanged"
        write_record(output, result)
        return result
    if target_main:
        reference = "refs/heads/main"
    else:
        api = HfApi(token=hf_token())
        marker = f"<!-- orbit-assets:{checkpoint.task_path}:{checkpoint.commit} -->"
        if output.exists():
            saved = json.loads(output.read_text())
            if (
                saved.get("repo_id") != checkpoint.repo_id
                or saved.get("commit") != checkpoint.commit
            ):
                raise AssetError("publication record belongs to a different asset checkpoint")
            result.update(saved)
        if not result.get("pr_number"):
            existing = next(
                (
                    item
                    for item in api.get_repo_discussions(
                        checkpoint.repo_id, repo_type="dataset", discussion_type="pull_request"
                    )
                    if item.status == "draft"
                    and any(
                        isinstance(event, DiscussionComment) and marker in event.content
                        for event in api.get_discussion_details(
                            checkpoint.repo_id, item.num, repo_type="dataset"
                        ).events
                    )
                ),
                None,
            )
            pr = existing or api.create_pull_request(
                checkpoint.repo_id,
                title,
                repo_type="dataset",
                description=description + "\n\n" + marker,
            )
            result.update(
                pr_number=pr.num,
                pr_url=f"https://huggingface.co/datasets/{checkpoint.repo_id}/discussions/{pr.num}",
                status="pending",
            )
            remote = _git(checkpoint.workspace, "ls-remote", "origin", f"refs/pr/{pr.num}").split()
            result["expected_head"] = remote[0] if remote else ""
            write_record(output, result)
        reference = f"refs/pr/{result['pr_number']}"
    current = _git(checkpoint.workspace, "ls-remote", "origin", reference).split()
    if not current or current[0] != checkpoint.commit:
        arguments = (
            [] if target_main else [f"--force-with-lease={reference}:{result['expected_head']}"]
        )
        _git(checkpoint.workspace, "push", *arguments, "origin", f"{checkpoint.commit}:{reference}")
    published = _git(checkpoint.workspace, "ls-remote", "origin", reference).split()
    if not published or published[0] != checkpoint.commit:
        raise AssetError("HF did not retain the accepted asset commit")
    result["status"] = "published"
    write_record(output, result)
    return result


def comment_asset_pr(checkpoint: AssetCheckpoint, publication: Path, message: str) -> None:
    from huggingface_hub import HfApi
    from huggingface_hub.community import DiscussionComment

    result = json.loads(publication.read_text())
    if result.get("repo_id") != checkpoint.repo_id or result.get("commit") != checkpoint.commit:
        raise AssetError("publication record belongs to a different asset checkpoint")
    if not result.get("pr_number"):
        return
    api = HfApi(token=hf_token())
    details = api.get_discussion_details(
        checkpoint.repo_id, result["pr_number"], repo_type="dataset"
    )
    comment = next(event for event in details.events if isinstance(event, DiscussionComment))
    if message.strip() not in comment.content:
        api.edit_discussion_comment(
            checkpoint.repo_id,
            result["pr_number"],
            comment.id,
            comment.content.rstrip() + "\n\n" + message.strip(),
            repo_type="dataset",
        )
