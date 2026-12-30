# Task assets

Task source, scripts, configuration and small fixtures are tracked by Git. Task assets are
files kept apart because of their size or lifecycle: ignored by Git and synchronized with
Hugging Face by `orbit assets`. They live in an `assets/` directory beside the files of the
stage that reads them, at these roots of a [Task folder](task-authoring.md):

| Root | Read by |
|---|---|
| `environment/assets/` | the image build, or the solver at a declared read-only mount |
| `tests/assets/` | verification, and each validation round's verifier where `tests/` validates |
| `validation/assets/` | the verifier of each [validation round](episode-protocol.md#validation-rounds) |
| `solution/assets/` | the oracle of the reference solution |
| `calibration/<case>/assets/` | the oracle of that [case](task-authoring.md#calibration) |

To the runtime they are ordinary files of their stage, uploaded with it and read through
relative paths such as `assets/reference.json`; `ORBIT_STAGE_DIR` gives a subprocess the
stage's absolute path. A stage's assets are therefore exactly as visible as the stage:
tests, validation and calibration assets are absent while the agent works, unless the Task
makes the stage that validates visible. Setup has no
asset root: large data it needs is built into the image, at a root-only location when the
agent must not read it. Running a Task never downloads assets. Source digests leave the
asset roots out. Orbit tracks asset contents separately.

## Runtime inputs

A Linux container Task can [mount](task-authoring.md) a directory instead of putting a
second copy in the image. Use `assets` or a subdirectory under `environment/assets/`
for one Task. To share a dataset across Tasks put the directory at `shared/<name>` in
the repository root, beside `tasks/`. Ignore `/shared/` in source Git. For example,
two Tasks can both declare the same training data and keep an answer key for scoring.

```toml
[[environment.mounts]]
source = "shared/training"
target = "/data/train"

[verifier]
environment_mode = "snapshot"

[[verifier.environment.mounts]]
source = "shared/answers"
target = "/data/answers"
```

The solver sees only its own mounts. A snapshot verifier keeps those and adds its
own. A separate verifier sees only its own mounts. Verifier-only mounts require
`snapshot` or `separate` and a shared source. Use `[[verifier.validation.environment.mounts]]`
for a distinct validation environment. When validation uses the final verifier it
inherits that verifier's inputs. Mounts control what the agent can see inside the
container. People with access to the dataset can read the files.

Name one shared directory per source. Use literal letters, digits, dots, underscores
and hyphens with no leading dot. Targets at or below `/data` must be disjoint from
other mounts and artifact volumes in that container. All mounts are read-only. Write
to a work directory or use an ordinary image COPY for a writable Task-local input.

Push the Task as usual to publish any declared local shared directories. To reuse
published inputs, pull the Task without a local copy under `shared/`. By default each
pull resolves the latest dataset once. Orbit caches identical shared inputs once per
checkout. Pull again to refresh. A change under a shared name affects all consumers
on their next pull. Keep the checkout and its `.orbit-cache/` together on storage
readable at the same path on every execution node, including Slurm. Avoid editing
inputs during a run. A [Provider](../../packages/orbit-run/src/orbit/run/providers/README.md#runtime-inputs)
that cannot mount them is ineligible.

## Offline software

Install software directly in the image recipe when a clean base can acquire the pinned
version and deploy it unattended from declared inputs. Machine authentication is allowed;
an interactive login, a verification code, a browser session or a manual installer step is
not a repeatable build input, and a version pin alone does not guarantee that an upstream
keeps old files.

Otherwise acquire, and if needed install or compile, the software once, and keep the
reusable offline materials as real files under
`environment/assets/softwares/<software_id>/`, one directory per software and version
(`editor_1`). Reuse a compatible package before preparing another; slow acquisition or
compilation also justifies one. Installed VM state alone is not a rebuildable asset. The
deployment script stays beside the build definition (the Dockerfile, `build.sh` or
`build.ps1`) and consumes only Task-local materials; no Task depends on another Task's
files. Windows software that needs repackaging uses the
[MSIX workflow](../guides/windows-task-images.md). Record each package's source, version,
integrity hash, compatible base and requirements, keep credentials out of it, and test it
from a clean base as the agent.

## Repository and access

Each Task source repository has one Hugging Face dataset,
`<namespace>/<source-repository-name>`, in that namespace's `assets` collection. The
namespace is `agents-last-exam` unless `ORBIT_ASSETS_NAMESPACE` names another. The
repository name comes from the `origin` URL, else the main Git directory, never a linked
worktree's directory. A Task with more than 1,000 asset files is published as one
`orbit-assets.tar.gz` at its dataset Task path to avoid per-file transfers. Its regular
files are below `task/` at their usual asset paths. Pull and restore expand it before
installing the Task, including executable bits. Otherwise dataset paths mirror source paths, such as
`tasks/example/tests/assets/expected.json`. Every file of an asset root is uploaded, whatever
an ignore rule says. A Git repository among the assets is refused, since Git cannot store its
`.git` directory; pack it into an archive the stage unpacks.

The first checkpoint may create the dataset, public with manual gated access: anyone sees
its file list, but only users an administrator approves can download, so contributors
request access on the dataset's page instead of joining the namespace and seeing its other
private datasets. It is gated before it becomes public, so tests, solutions and licensed
software are never downloadable unapproved. An existing dataset keeps its owner's settings.

Every Hugging Face call and Git request uses `ORBIT_HF_TOKEN`, normally from the checkout's
`.env`, or is anonymous, which is enough to pull a public dataset. The operator's own
`HF_TOKEN` and cached Hugging Face login are never used, so the checkout decides which
account Orbit acts as.
Asset sync keeps credentials out of Git URLs and Task files. It grants no access to
Dockerfiles. For a model downloaded directly from its publisher at build time, see
[gated models](../guides/development.md#gated-models). Pulling needs Git, and checkpoints
and uploads Git LFS too.

Pull stages downloads in the repository's `.orbit-cache/` so installing a directory
on the same filesystem only moves it. Allow space for the compressed archive during
unpacking and for the previous version until replacement succeeds.

## Local versions

Each Job's asset changes are committed locally, in a Git LFS worktree of its own, so
concurrent Jobs never overwrite each other's files, and a checkpoint records the accepted
commit. The worktree checks out its Task, the shared inputs it declares and files in
their parent directories, including `.gitattributes`. Other Tasks stay in the index.
A Task is dirty when its assets differ from that commit, judged by file metadata
rather than by hashing every file. A missing LFS object is an error, never an accepted
pointer file.

An orchestrator uses:

```bash
orbit assets checkpoint TASK --workspace JOB_ASSET_WORKTREE --branch jobs/JOB --output REF.json
orbit assets check TASK --checkpoint REF.json
orbit assets restore TASK --checkpoint REF.json
orbit assets diff --before BEFORE.json --after AFTER.json
orbit assets materialize --checkpoint REF.json --output EMPTY_DIRECTORY
orbit assets publish --checkpoint REF.json --title 'Build example' --description BODY.md --output PUBLICATION.json
orbit assets comment-pr --checkpoint REF.json --publication PUBLICATION.json --message-file SOURCE_PR_LINK.md
```

`diff` prints a JSON array of Task-relative paths; `materialize` writes the asset roots of
the recorded commit into an empty directory. The orchestrator pairs source and asset
commits in its own records; nothing extra goes into the Task repository.

## Publication and manual synchronization

`publish` pushes the accepted commit to a draft Hugging Face PR against `main` for an
administrator to review, and never merges; an unchanged asset tree opens no PR.

```bash
orbit assets status TASK
orbit assets pull TASK                       # current main
orbit assets pull TASK --revision HF_SHA     # a fixed published version
orbit assets push TASK                       # explicit manual sync to main
```

`push` copies the Task's asset roots over the current `main` and needs a fast-forward; it
finds the namespace's `assets` collection itself, unless `--collection` or
`ORBIT_ASSETS_COLLECTION` names it. A Task with nothing `main` lacks is skipped, and one
whose assets changed on `main` since it was pulled or pushed is refused, so an older copy
never replaces newer assets; pull it again first. `pull` refuses an existing asset root
unless `--force` replaces it, resolves a revision to an immutable SHA first, and restores
the executable bits the commit records. Recovery, verification and export from a recorded
version use that SHA or the saved checkpoint, never a moving branch. The run records the commit for provenance. Reuse and reverification compare
the Task's asset paths, modes and Git blob IDs (including LFS pointers), plus those of
its declared shared directories. Changing another Task alone preserves reuse. A
repacked archive with different bytes counts as a change. Dirty assets disable reuse.
Older records without a digest still depend on their original commit.
