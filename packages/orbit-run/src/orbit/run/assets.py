"""Synchronize Task-local assets with same-named Hugging Face datasets."""

from __future__ import annotations

import fcntl
import gzip
import json
import os
import re
import shutil
import tarfile
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from orbit.core.config import resolve_asset_collection
from orbit.core.errors import AssetError
from orbit.core.ids import content_hash
from orbit.core.sandbox import ShownDirectory
from orbit.core.task import CALIBRATION_DIR, Task, TaskAssetObservation, TaskSourceContext
from orbit.core.taskspec import AssetMount
from orbit.run.secrets import hf_token

if TYPE_CHECKING:
    from huggingface_hub import HfApi

    from orbit.run.tasksets.manifest import TaskFolder

#: Where every Task keeps assets, relative to its folder: beside the files that read them.
#: The reference solution's are ``solution/assets``; each further calibration case has one
#: more, ``calibration/<case>/assets``; ``asset_roots`` lists them all.
ASSET_ROOTS: tuple[str, ...] = (
    "environment/assets",
    "tests/assets",
    "validation/assets",
    "solution/assets",
)
DEFAULT_NAMESPACE = "agents-last-exam"
ASSET_BUNDLE = "orbit-assets.tar.gz"
MAX_LOOSE_FILES = 1000

__all__ = [
    "ASSET_ROOTS",
    "AssetRepositorySelection",
    "AssetSyncResult",
    "asset_roots",
    "asset_status",
    "mounted_assets",
    "observe_task_assets",
    "pull_assets",
    "push_assets",
    "select_asset_repositories",
]


@dataclass(frozen=True)
class AssetLocation:
    folder: TaskFolder
    shared: tuple[str, ...] = ()

    @property
    def source(self) -> TaskSourceContext:
        return self.folder.source


@dataclass(frozen=True)
class AssetRepositorySelection:
    repository_name: str
    repository_root: Path
    tasks: tuple[AssetLocation, ...]


@dataclass(frozen=True)
class AssetSyncResult:
    repository: str
    remote_repo_id: str
    commit: str
    tasks: tuple[TaskAssetObservation, ...]


def asset_roots(task_root: Path) -> tuple[str, ...]:
    """The asset roots of the Task folder at ``task_root``, relative to it, whether or not
    they exist: one for each fixed root and one for each calibration case directory there.

    The Task loader leaves them out of source digests, so it imports this from here.
    """
    cases = sorted(path.name for path in (task_root / CALIBRATION_DIR).glob("*/"))
    return (*ASSET_ROOTS, *(f"{CALIBRATION_DIR}/{case}/assets" for case in cases))


def _held_roots(task_root: Path) -> list[str]:
    """The asset roots that hold files below ``task_root``, as an asset commit's tree does."""
    return [root for root in asset_roots(task_root) if (task_root / root).is_dir()]


def _asset_roots(task: Task | AssetLocation) -> tuple[Path, ...]:
    if task.folder is None:
        return ()
    root = task.folder.root
    validate_asset_paths(root)
    return tuple(path for relative in asset_roots(root) if (path := root / relative).is_dir())


def _task_path(task: AssetLocation) -> str:
    if task.source.task_relative_path is None:
        raise AssetError("asset commands require Tasks inside a Git repository")
    return task.source.task_relative_path


def shared_names(task: Task | AssetLocation) -> tuple[str, ...]:
    return task.shared if isinstance(task, AssetLocation) else task.spec.shared_assets


def _shared_dirs(
    root: Path, names: Sequence[str], marker: dict, *, standalone: bool = False
) -> dict[str, Path]:
    result = {}
    for name in names:
        local = root / name
        key = marker.get("shared", {}).get(name)
        if not local.exists() and key is not None:
            if not re.fullmatch("[0-9a-f]{64}", key):
                raise AssetError("Invalid shared asset cache key")
            local = (root.parent if standalone else root) / ".orbit-cache/shared" / key
        if local.resolve() != local or not local.is_dir():
            raise AssetError(
                f"Missing shared input {name}. Download the Task assets or supply {root / name}."
            )
        result[name] = local
    return result


def _shared_inventory(dirs: dict[str, Path]) -> list[dict[str, int | str]]:
    return [
        {
            "path": name + "/" + path.relative_to(root).as_posix(),
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "executable": stat.st_mode & 0o111,
        }
        for name, root in sorted(dirs.items())
        for path in _regular_files(root)
        if (stat := path.stat())
    ]


def _check_shared_cache(name: str, target: Path) -> bool:
    if not target.exists():
        return False
    stamp = target.with_suffix(".json")
    if not stamp.exists() or json.loads(stamp.read_text()) != _shared_inventory({name: target}):
        raise AssetError(f"Shared cache modified. Move {target} aside and retry.")
    return True


def _install_shared(name: str, source: Path, target: Path) -> None:
    target.with_suffix(".json").write_text(json.dumps(_shared_inventory({name: source})))
    source.rename(target)


def _tree_key(tree: dict[str, str], root: str) -> str:
    entries = {p: oid for p, oid in tree.items() if p.startswith(root + "/")}
    if not entries:
        raise AssetError(f"No files at {root} in the asset dataset")
    return content_hash(entries).removeprefix("sha256:")


def _task_digest(tree: dict[str, str], task: AssetLocation) -> str | None:
    prefixes = tuple(name + "/" for name in (_task_path(task), *task.shared))
    entries = {path: oid for path, oid in tree.items() if path.startswith(prefixes)}
    return content_hash(entries) if entries else None


def observe_task_assets(task: Task | AssetLocation) -> TaskAssetObservation | None:
    if task.folder is None:
        return None
    roots = _asset_roots(task)
    source = task.source
    names = shared_names(task)
    # A standalone download can carry the same local cache metadata beside task/.
    parent = task.folder.root.parent
    standalone = bool(
        names
        and task.folder.root.name == "task"
        and (_state_path(parent).is_file() or (parent / "shared").is_dir())
        and parent != source.repository_root
    )
    root = parent if standalone else source.repository_root
    if not root:
        if isinstance(task, Task):
            task.shared_inputs = _shared_dirs(parent, names, {})
        return (
            TaskAssetObservation("", str(task.folder.root), None, True) if roots or names else None
        )
    with _repository_lock(root, exclusive=True):
        state = _read_state(root, None if standalone else source.repository_name)
        markers = state["tasks"]
        assert isinstance(markers, dict)
        key = "task" if standalone else source.task_relative_path
        marker = markers.get(key)
        if not roots and not names and not isinstance(marker, dict):
            return None
        dirs = _shared_dirs(root, names, marker or {}, standalone=standalone)
        if isinstance(task, Task):
            task.shared_inputs = dirs
        inventory = _asset_inventory(task)
        # The commit may hold a case's assets that were not placed because the Task had no
        # such case then; once it has, they are missing.
        held = marker.get("held", []) if isinstance(marker, dict) else []
        applicable = asset_roots(task.folder.root)
        missing = any(
            root in applicable and not (task.folder.root / root).is_dir() for root in held
        )
        dirty = not isinstance(marker, dict) or marker.get("inventory") != inventory or missing
        commit = marker.get("commit") if isinstance(marker, dict) else None
        if marker and marker.get("shared_inventory", []) != _shared_inventory(dirs):
            dirty = True
        observation = TaskAssetObservation(
            str(state["repository"]),
            str((marker or {}).get("task_path", key)),
            commit if isinstance(commit, str) else None,
            dirty,
            (marker or {}).get("digest"),
            (marker or {}).get("shared_commits", {}),
        )
        if isinstance(marker, dict) and marker.get("dirty") != dirty:
            marker["dirty"] = dirty
            _write_state(root, state)
        return observation


def asset_status(paths: Sequence[Path]) -> tuple[TaskAssetObservation, ...]:
    return tuple(
        observation
        for selection in select_asset_repositories(paths)
        for task in selection.tasks
        if (observation := observe_task_assets(task)) is not None
    )


def select_asset_repositories(paths: Sequence[Path]) -> tuple[AssetRepositorySelection, ...]:
    from orbit.run.tasksets.manifest import load_tasks

    tasks_by_root: dict[Path, AssetLocation] = {}
    for path in paths:
        for task in load_tasks(path.expanduser().resolve()):
            tasks_by_root[task.folder.root] = AssetLocation(task.folder, task.spec.shared_assets)

    repositories: dict[Path, list[AssetLocation]] = {}
    names: dict[str, Path] = {}
    for task in tasks_by_root.values():
        source = task.source
        if not source.repository_root or not source.repository_name:
            raise AssetError("asset commands require Tasks inside a Git repository")
        previous = names.get(source.repository_name)
        if previous is not None and previous != source.repository_root:
            raise AssetError(f"ambiguous Task repository name {source.repository_name!r}")
        names[source.repository_name] = source.repository_root
        repositories.setdefault(source.repository_root, []).append(task)
    return tuple(
        AssetRepositorySelection(
            items[0].source.repository_name or root.name,
            root,
            tuple(sorted(items, key=_task_path)),
        )
        for root, items in sorted(repositories.items(), key=lambda item: str(item[0]))
    )


def pack_assets(task: Path, output: Path) -> None:
    """Write a reproducible LFS object independent of host ownership and timestamps."""
    with (
        output.open("wb") as raw,
        gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0, compresslevel=1) as stream,
        tarfile.open(fileobj=stream, mode="w|") as archive,
    ):
        for root in asset_roots(task):
            for path in _regular_files(task / root):
                member = tarfile.TarInfo("task/" + path.relative_to(task).as_posix())
                member.size = path.stat().st_size
                member.mode = 0o755 if path.stat().st_mode & 0o100 else 0o644
                with path.open("rb") as source:
                    archive.addfile(member, source)


def unpack_assets(task: Path) -> None:
    """Expand a bundled dataset in its temporary tree before installing any assets."""
    bundle = task / ASSET_BUNDLE
    if not bundle.exists() and not bundle.is_symlink():
        return
    validate_asset_paths(task)
    if (
        not bundle.is_file()
        or bundle.is_symlink()
        or any((task / root).exists() for root in asset_roots(task))
    ):
        raise AssetError("Expected a single asset bundle without loose assets")
    has_files = False
    try:
        with gzip.open(bundle, "rb") as stream, tarfile.open(fileobj=stream, mode="r|") as archive:
            for member in archive:
                if member.isdir():
                    continue
                parts = Path(member.name).parts
                valid = (len(parts) >= 4 and "/".join(parts[1:3]) in ASSET_ROOTS) or (
                    len(parts) >= 5 and parts[1] == CALIBRATION_DIR and parts[3] == "assets"
                )
                if (
                    not valid
                    or parts[0] != "task"
                    or not member.isfile()
                    or ".." in parts
                    or ".git" in parts
                    or "\\" in member.name
                ):
                    raise AssetError(f"Invalid asset bundle entry: {member.name}")
                path = task.joinpath(*parts[1:])
                path.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise AssetError(f"Missing asset data: {member.name}")
                with path.open("xb") as output:
                    shutil.copyfileobj(source, output)
                path.chmod(0o755 if member.mode & 0o100 else 0o644)
                has_files = True
            if not has_files:
                raise AssetError("Empty asset bundle")
            # Consume the gzip trailer before replacing local assets.
            while stream.read(1024 * 1024):
                pass
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise AssetError(f"Invalid asset bundle: {exc}") from exc
    bundle.unlink()


def pull_assets(
    paths: Sequence[Path],
    *,
    force: bool = False,
    revision: str | None = None,
) -> tuple[AssetSyncResult, ...]:
    from huggingface_hub import HfApi, snapshot_download
    from huggingface_hub.errors import HfHubHTTPError

    from orbit.run.asset_git import committed_tree

    selections = select_asset_repositories(paths)
    if not force:
        for selection in selections:
            _require_absent_assets(selection.tasks)
    api = HfApi(token=hf_token())
    results: list[AssetSyncResult] = []
    for selection in selections:
        remote_repo_id = asset_repo_id(selection.repository_name)
        try:
            info = api.repo_info(remote_repo_id, repo_type="dataset", revision=revision or "main")
        except HfHubHTTPError as exc:
            raise AssetError(f"could not read dataset {remote_repo_id}: {exc}") from exc
        commit = info.sha
        if not commit:
            raise AssetError(f"dataset {remote_repo_id} has no resolved commit")
        # The submitter's system temp directory may be small or memory-backed.
        # Stage beside the checkout so installing a whole dataset is normally a rename.
        cache = selection.repository_root / ".orbit-cache"
        cache.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache, prefix="pull-") as temporary:
            downloaded = Path(temporary)
            try:
                names = sorted({n for task in selection.tasks for n in task.shared})
                tree = committed_tree(
                    remote_repo_id, commit, [_task_path(task) for task in selection.tasks], names
                )
                executables = {path for path, entry in tree.items() if entry.startswith("100755 ")}
                for name in names:
                    if (selection.repository_root / name).exists():
                        raise AssetError(f"Move local {name} aside before pulling shared assets")
                    target = cache / "shared" / _tree_key(tree, name)
                    with _repository_lock(target.parent / ".locks" / target.name, exclusive=True):
                        if _check_shared_cache(name, target):
                            continue
                        snapshot_download(
                            repo_id=remote_repo_id,
                            token=hf_token(),
                            repo_type="dataset",
                            revision=commit,
                            allow_patterns=[name + "/**"],
                            local_dir=downloaded,
                        )
                        _restore_executable_bits(downloaded, [name], executables)
                        source = downloaded / name
                        if {str(p.relative_to(downloaded)) for p in _regular_files(source)} != {
                            p for p in tree if p.startswith(name + "/")
                        }:
                            raise AssetError(f"Incomplete download of {name}")
                        _install_shared(name, source, target)
                snapshot_download(
                    repo_id=remote_repo_id,
                    token=hf_token(),
                    repo_type="dataset",
                    revision=commit,
                    # HF's ``*`` matches ``/`` too, so the case pattern also takes deeper
                    # paths, which no asset root holds.
                    allow_patterns=[
                        pattern
                        for task in selection.tasks
                        for pattern in (
                            *(f"{_task_path(task)}/{root}/**" for root in ASSET_ROOTS),
                            f"{_task_path(task)}/{CALIBRATION_DIR}/*/assets/**",
                            f"{_task_path(task)}/{ASSET_BUNDLE}",
                        )
                    ],
                    local_dir=downloaded,
                )
                _restore_executable_bits(
                    downloaded, [_task_path(task) for task in selection.tasks], executables
                )
                for task in selection.tasks:
                    unpack_assets(downloaded / _task_path(task))
                with _repository_lock(selection.repository_root, exclusive=True):
                    if not force:
                        _require_absent_assets(selection.tasks)
                    observations = _replace_selected_assets(selection, downloaded, commit, tree)
            except AssetError:
                raise
            except Exception as exc:
                raise AssetError(
                    f"could not pull assets for {selection.repository_name}: {exc}"
                ) from exc
        results.append(
            AssetSyncResult(
                selection.repository_name,
                remote_repo_id,
                commit,
                observations,
            )
        )
    return tuple(results)


def _restore_executable_bits(downloaded: Path, roots: Sequence[str], executables: set[str]) -> None:
    """Give each downloaded asset file the executable bits of its commit, which a download
    does not carry: as on a Git checkout, executable wherever readable, or not at all."""
    for root in roots:
        for path in _regular_files(downloaded / root):
            mode = path.stat().st_mode & 0o7777
            if path.relative_to(downloaded).as_posix() in executables:
                path.chmod(mode | ((mode & 0o444) >> 2))
            else:
                path.chmod(mode & ~0o111)


def _require_absent_assets(tasks: Sequence[AssetLocation]) -> None:
    for task in tasks:
        for relative in asset_roots(task.folder.root):
            root = task.folder.root / relative
            if root.exists() or root.is_symlink():
                raise AssetError(
                    f"local assets already exist at {root}; pass --force to replace them"
                )


def push_assets(
    paths: Sequence[Path], *, collection: str | None = None
) -> tuple[AssetSyncResult, ...]:
    from orbit.run.asset_git import checkpoint_assets, publish_assets

    results: list[AssetSyncResult] = []
    for selection in select_asset_repositories(paths):
        for task in selection.tasks:
            name = task.folder.root.name
            workspace = (
                selection.repository_root / ".orbit-cache/asset-worktrees" / _task_path(task)
            )
            checkpoint = checkpoint_assets(
                task.folder.root,
                workspace=workspace,
                branch=f"manual/{_task_path(task)}",
                collection=collection,
                onto_main=True,
            )
            if checkpoint.commit is None:
                continue
            publish_assets(
                checkpoint,
                title=f"Update {name} assets",
                description="",
                output=workspace.with_suffix(".publication.json"),
                target_main=True,
            )
            results.append(
                AssetSyncResult(
                    selection.repository_name,
                    checkpoint.repo_id,
                    checkpoint.commit,
                    asset_status([task.folder.root]),
                )
            )
    return tuple(results)


def asset_namespace() -> str:
    """The Hugging Face organization or user that owns asset datasets and their collection."""
    return os.environ.get("ORBIT_ASSETS_NAMESPACE", "").strip() or DEFAULT_NAMESPACE


def asset_repo_id(repository_name: str) -> str:
    return f"{asset_namespace()}/{repository_name}"


def asset_collection(api: HfApi, collection: str | None = None) -> str:
    """Resolve the namespace's assets collection without depending on the caller's account."""
    namespace = asset_namespace()
    configured = collection or os.environ.get("ORBIT_ASSETS_COLLECTION", "").strip()
    if configured:
        slug = resolve_asset_collection(configured).collection_slug
        item = api.get_collection(slug)
        if not slug.startswith(f"{namespace}/") or item.title != "assets":
            raise AssetError(f"asset collection must be {namespace}'s assets collection")
        return slug
    matches = [item for item in api.list_collections(owner=namespace) if item.title == "assets"]
    if len(matches) == 1:
        return matches[0].slug
    if not matches:
        return api.create_collection(
            "assets", namespace=namespace, private=True, exists_ok=True
        ).slug
    raise AssetError(f"{namespace} must have exactly one assets collection")


def ensure_asset_repository(repository_name: str, collection: str | None = None) -> tuple[str, str]:
    """The Task repository's asset dataset, in the namespace's assets collection.

    A missing one is created public with manual gated access, and gated before it is public, so
    it is never open. An existing one keeps the settings its owner chose.
    """
    from huggingface_hub import HfApi

    api = HfApi(token=hf_token())
    repo_id = asset_repo_id(repository_name)
    if not api.repo_exists(repo_id, repo_type="dataset"):
        api.create_repo(repo_id, repo_type="dataset", private=True, exist_ok=True)
        api.update_repo_settings(repo_id, repo_type="dataset", gated="manual")
        api.update_repo_settings(repo_id, repo_type="dataset", private=False)
    slug = asset_collection(api, collection)
    api.add_collection_item(slug, repo_id, "dataset", exists_ok=True)
    return repo_id, slug


def _replace_selected_assets(
    selection: AssetRepositorySelection, downloaded: Path, commit: str, tree: dict[str, str]
) -> tuple[TaskAssetObservation, ...]:
    """Install a temporary tree and record its roots, including uninstalled calibration cases."""
    entries: list[tuple[Path, Path, Path]] = []
    held = {}
    markers = _read_state(selection.repository_root, selection.repository_name)["tasks"]
    assert isinstance(markers, dict)
    for task in selection.tasks:
        task_path = _task_path(task)
        validate_asset_paths(task.folder.root)
        validate_asset_paths(downloaded / task_path)
        held[task_path] = _held_roots(downloaded / task_path)
        # Keep existing inodes and build-context timestamps across unrelated updates.
        previous = markers.get(task_path)
        digest = _task_digest(tree, task)
        if (
            digest
            and previous
            and previous.get("digest") == digest
            and previous.get("inventory") == _asset_inventory(task)
            and all(
                (task.folder.root / name).is_dir()
                for name in held[task_path]
                if name in asset_roots(task.folder.root)
            )
        ):
            continue
        for root in asset_roots(task.folder.root):
            source = downloaded / task_path / root
            destination = task.folder.root / root
            backup = destination.with_name(f".{destination.name}.orbit-backup")
            if source.is_dir():
                list(_regular_files(source))
            entries.append((source, destination, backup))

    for _, _, backup in entries:
        shutil.rmtree(backup, ignore_errors=True)
    replaced = []
    try:
        for source, destination, backup in entries:
            if destination.exists():
                destination.rename(backup)
            replaced.append((destination, backup))
            if source.is_dir():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(source, destination)
        observations = _mark_clean(selection, commit, held, tree=tree)
    except Exception:
        for destination, backup in reversed(replaced):
            shutil.rmtree(destination, ignore_errors=True)
            if backup.exists():
                backup.rename(destination)
        raise
    for _, _, backup in entries:
        shutil.rmtree(backup, ignore_errors=True)
    return observations


def _mark_clean(
    selection: AssetRepositorySelection,
    commit: str,
    roots: dict[str, list[str]] | None = None,
    *,
    tree: dict[str, str] | None = None,
) -> tuple[TaskAssetObservation, ...]:
    """Record each Task's assets as the clean state of ``commit``.

    ``roots`` lists the commit's asset roots by Task path. Without it the commit holds
    what each Task now has. A marker records the roots the commit holds, so a case's assets
    left out for want of its directory count as missing once the case is there.
    """
    state = _read_state(selection.repository_root, selection.repository_name)
    markers = state["tasks"]
    assert isinstance(markers, dict)
    observations: list[TaskAssetObservation] = []
    for task in selection.tasks:
        task_path = _task_path(task)
        held = _held_roots(task.folder.root) if roots is None else roots[task_path]
        if _asset_roots(task) or held or task.shared:
            digest = _task_digest(tree or {}, task)
            shared = {name: _tree_key(tree or {}, name) for name in task.shared}
            marker = {"shared": shared}
            dirs = _shared_dirs(selection.repository_root, task.shared, marker)
            if roots is not None and any(
                path == selection.repository_root / name for name, path in dirs.items()
            ):
                raise AssetError("Local shared inputs appeared during synchronization")
            markers[task_path] = {
                "digest": digest,
                "shared": shared,
                "shared_inventory": _shared_inventory(dirs),
                "commit": commit,
                "dirty": False,
                "held": held,
                "inventory": _asset_inventory(task),
            }
            observations.append(
                TaskAssetObservation(selection.repository_name, task_path, commit, False, digest)
            )
        else:
            markers.pop(task_path, None)
    _write_state(selection.repository_root, state)
    return tuple(observations)


def _asset_inventory(task: Task | AssetLocation) -> list[dict[str, int | str]]:
    if task.folder is None:
        return []
    task_root = task.folder.root
    inventory: list[dict[str, int | str]] = []
    for root in _asset_roots(task):
        for path in (root, *sorted(root.rglob("*"))):
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise AssetError(f"Task assets support only regular files and directories: {path}")
            if path.name.casefold() == ".git":
                raise AssetError(
                    "Task assets cannot hold a Git repository, which the asset dataset cannot "
                    f"store; pack it into an archive: {path}"
                )
            stat = path.stat()
            inventory.append(
                {
                    "path": path.relative_to(task_root).as_posix(),
                    "type": "file" if path.is_file() else "directory",
                    "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                    "executable": stat.st_mode & 0o111,
                }
            )
    return inventory


def mounted_assets(
    task_root: Path, mounts: Sequence[AssetMount], shared: dict[str, Path] | None = None
) -> tuple[ShownDirectory, ...]:
    """Resolve the input directory without following links to other Host paths."""
    result = []
    for mount in mounts:
        if mount.source.startswith("shared/"):
            if not shared or mount.source not in shared:
                raise AssetError(f"Missing shared input {mount.source}")
            path = shared[mount.source]
        else:
            path = task_root.resolve() / "environment" / mount.source
        if path.resolve() != path or not path.is_dir():
            raise AssetError(
                f"environment.mounts requires a real directory at {path}. "
                "Restore the Task assets before running."
            )
        result.append(ShownDirectory(source=str(path), target=mount.target))
    return tuple(result)


def validate_asset_paths(task_root: Path) -> None:
    """Each asset root and every directory above it must be a real directory."""
    paths = {
        task_root / path for root in asset_roots(task_root) for path in (root, *Path(root).parents)
    }
    for path in sorted(paths):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise AssetError(f"asset directory must be a real directory: {path}")


def _regular_files(root: Path) -> Iterator[Path]:
    if root.is_symlink():
        raise AssetError(f"Task assets support only regular files and directories: {root}")
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*")):
        if path.name.casefold() == ".git":
            raise AssetError(f"Assets cannot contain a Git repository: {path}")
        if path.is_symlink() or (path.exists() and not path.is_file() and not path.is_dir()):
            raise AssetError(f"Task assets support only regular files and directories: {path}")
        if path.is_file():
            yield path


def _state_path(repository_root: Path) -> Path:
    return repository_root / ".orbit-cache" / "assets.json"


def _read_state(repository_root: Path, repository: str | None) -> dict[str, object]:
    path = _state_path(repository_root)
    if not path.is_file():
        return {"schema_version": 1, "repository": repository, "tasks": {}}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AssetError(f"invalid asset state {path}: {exc}") from exc
    if value.get("schema_version") != 1 or (
        repository is not None and value.get("repository") != repository
    ):
        raise AssetError(f"incompatible asset state {path}")
    if not isinstance(value.setdefault("tasks", {}), dict):
        raise AssetError(f"invalid asset state {path}: tasks must be an object")
    return value


def _write_state(repository_root: Path, state: dict[str, object]) -> None:
    path = _state_path(repository_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


@contextmanager
def _repository_lock(repository_root: Path, *, exclusive: bool) -> Iterator[None]:
    lock = repository_root / ".orbit-cache" / "assets.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
