# Task authoring contract

A Task is one self-contained folder: nothing outside it affects it, so it can be reviewed,
moved, and exported on its own. This document owns its directory, configuration,
environment, data visibility, and stage interfaces. Design and acceptance standards belong
to the [Task quality standard](task-quality-standard.md), scoring and Judge APIs to
[Verification](verification.md), and how the stages run to the
[Episode protocol](episode-protocol.md).

The format is based on Harbor's task format (`task.toml`, `environment/`, `tests/`,
`solution/`). A field Orbit implements as Harbor does keeps Harbor's name, table and
meaning. A field Orbit adds sits in the Harbor table of what it configures, under a name
Harbor gives no other meaning: a separate namespace would not stop one name meaning two
things, and would have to mirror every table it extends. The exception is `[[calibration]]`,
which no Harbor table configures; `validation/` and `calibration/` are Orbit's directories.
`schema_version` is the Orbit version, major and minor, in which the format last changed,
and Orbit reads exactly that value as its own format, so a file written for another format
fails as it loads instead of being read with a different meaning.

## Task folder

```text
my-task/
├── task.toml                  # Task configuration
├── instruction.md             # instruction shown to the evaluated agent
├── README.md                  # optional; describes the Task to people
├── environment/               # the machine the agent starts on
│   ├── Dockerfile             # Linux container image; context environment/ without setup/
│   ├── build.sh               # Linux or macOS VM image on [environment].image, same context
│   ├── build.ps1              # Windows VM image on [environment].image, same context
│   └── setup/                 # optional per-episode initialization
│       └── setup.sh           # setup.ps1 on Windows
├── tests/                     # verification
│   ├── test.sh                # test.ps1 on Windows
│   ├── verify.py
│   └── Dockerfile             # optional separate-verifier image (context tests/)
├── validation/                # Orbit; optional verifier whose results the agent receives
│   ├── test.sh                # as tests/test.sh
│   └── verify.py
├── solution/                  # the reference solution
│   └── solve.sh               # solve.ps1 on Windows
└── calibration/               # Orbit; optional further known final states and their scores
    └── missing-summary/       # one directory per further case
        └── solve.sh
```

Required files are `task.toml`, `instruction.md`, `tests/test.sh` and `solution/solve.sh`
(`test.ps1` and `solve.ps1` on Windows); every further [calibration case](#calibration)'s
directory holds the same `solve` entry, and [`validation/`](#validation), when there is one,
the `test` entry. No episode reads `README.md`, so it is in no identity of the Task and
editing it changes nothing a run records. `[environment].image` and `environment/` decide
the solver's image:

- `environment/Dockerfile` builds a Linux container. It names its base in `FROM`, so an
  `image` beside it fails, and any `build.sh` beside it is only a file in its context.
- `environment/build.sh` on Linux and macOS, `environment/build.ps1` on Windows, builds a VM
  on the VM image `image` names.
- `image` alone is used directly.

Windows and macOS Tasks run only in VMs, so a Dockerfile fails there. A Linux image used
directly is a VM when `image` is an absolute path to a qcow2 or names an Orbit VM disk, and
a container when it names a container image
([Sandbox image](sandbox-image.md#source-selection-and-identity)). Every image build has
`environment/` as its context, `setup/` excluded.

## task.toml

`task.toml` is strict, and small. Orbit's form requires only `schema_version` and
`[task].name`; every other key has a default, so a Task states what makes it different. An
unknown key fails, and a Harbor key Orbit does not implement fails with a message saying
so. The annotated shape below describes every key of Orbit's format, with `Orbit` marking
the ones Harbor does not have; the Harbor keys Orbit also reads are in
[Harbor compatibility](#harbor-compatibility). A Task that departs from this form in a way
that changes what runs, such as a Harbor Task or an image that names no exact version,
loads with a warning, which every command that loads it prints and the RunLock records in
`task.warnings`; only an error fails `orbit lint`.

```toml
schema_version = "0.2"                      # required; exactly this
artifacts = [                               # outcome paths
  "output",                                 # below where the agent starts
  "/home/user/games/*.sgf",
  { source = "/srv/app", exclude = [".venv", "*.pyc"], destination = "app" },
]

[task]                                      # required
name = "agentslastexam/my-task"             # required org/name, unique in its collection
description = "Summarize the corpus."       # descriptive
version = "1.0"                             # descriptive
authors = [{ name = "Ada", email = "ada@example.org" }]  # descriptive
keywords = ["document-analysis"]            # descriptive

[metadata]                                  # free-form values; no runtime behavior
network_justification = "the Task reads one publisher's live catalog"

[environment]                               # the solver's machine
os = "linux"                                # linux | windows | macos; default linux
# image = "registry.example/image:tag"      # Orbit; used directly, or a build script's base
build_timeout_sec = 3600                    # seconds the Task's own build may run; default 3600
# build_secrets = ["hf_token"]              # Orbit, for this Dockerfile only
cpus = 2                                    # whole CPUs; default 2
memory_mb = 8192                            # default 8192
storage_mb = 16384                          # disk over the image; default 16384 (16 GiB)
gpus = 0                                    # GPU count, not indices; default 0
# gpu_types = ["RTX-PRO-6000", "L40S"]      # models any of which will do; default any
# gpu_memory_mb = 8192                      # Orbit; MiB needed on each GPU; default whole GPUs
container_features = []                     # Orbit; such as ["perf", "mount"]; default none
# nodes = 2                                 # Orbit; machines of this size; default 1
env = { CATALOG_TOKEN = "${CATALOG_TOKEN}", REGION = "eu" }  # see Variables
skills_dir = "/skills"                      # absolute; the Task's Skills in the image

[[environment.mcp_servers]]                 # one table per server
name = "search"
transport = "stdio"                         # stdio | streamable-http
command = "/opt/search-mcp/server"          # stdio: a program in the image
args = ["--index", "/srv/index"]            # stdio
# url = "https://mcp.example.org/mcp"       # streamable-http
# headers = { Authorization = "Bearer ${SEARCH_TOKEN}" }  # streamable-http

[agent]                                     # the evaluated agent and the oracle
user = "user"                               # account in the image; default user
timeout_sec = 1800                          # positive seconds; default 1800
network_mode = "allowlist"                  # no-network | allowlist | blocklist | public; default no-network
allowed_hosts = ["catalog.example.org"]     # required, and only, for allowlist
# blocked_hosts = ["github.com"]            # Orbit; required, and only, for blocklist
sudo = false                                # Orbit; sudo works exactly when true, always for root on Linux and macOS
# workdir = "project"                       # Orbit; where the agent starts; default its home
validation_rounds = 0                       # Orbit; validation results it gets; default 0

[verifier]
reward_decimals = 3                         # Orbit; 0 to 15, default 3, for all stages
timeout_sec = 600                           # positive seconds; default 600
environment_mode = "separate"               # shared | separate | snapshot (Orbit)
env = { REFERENCE_DB = "${REFERENCE_DB}" }  # the verifier only
# user = "grader"                           # account it runs as on Linux and macOS; default root
# network_mode = "no-network"               # default public
# allowed_hosts = ["pypi.org"]              # with allowlist, as in [agent]
# blocked_hosts = ["github.com"]            # Orbit; with blocklist, as in [agent]

# [verifier.judges.llm]                     # Orbit, optional Judge defaults for all stages
# [verifier.judges.agent]                   # see Judge tools for both tables

[[verifier.collect]]                        # one per command; see Collecting runtime state
command = "pg_dump shop > /tmp/shop.sql"    # run where the agent starts, before verification
timeout_sec = 60                            # positive seconds; default 60
# user = "postgres"                         # account it runs as on Linux and macOS; default root

[verifier.environment]                      # a separate or snapshot verifier's own sandbox
# image = "registry.example/verifier:tag"   # Orbit; separate only; not with tests/Dockerfile
build_timeout_sec = 3600                    # separate only; default 3600
cpus = 1                                    # default [environment].cpus
memory_mb = 4096                            # default [environment].memory_mb
storage_mb = 16384                          # default [environment].storage_mb
gpus = 0                                    # default 0
# gpu_types = ["H100"]                      # default any
# gpu_memory_mb = 4096                      # Orbit; default whole GPUs
container_features = []                     # Orbit; default none
# nodes = 1                                 # Orbit; default 1
env = {}                                    # replaces [environment].env

[verifier.validation]                       # Orbit; the rounds' verifier; default [verifier]
timeout_sec = 300                           # overrides [verifier] for validation rounds
environment_mode = "snapshot"               # shared | separate | snapshot
env = { SPLIT = "validation" }              # over [verifier].env, by variable
# network_mode = "public"                   # with its hosts, replaces [verifier]'s whole
# user = "grader"                           # as [verifier].user
visibility = false                          # a copy the agent can read; default false

[verifier.validation.environment]           # over [verifier.environment], key by key
# image = "registry.example/val:tag"        # separate only; not with validation/Dockerfile
cpus = 2                                    # here [verifier.environment]'s 1 otherwise

[solution]
env = { CATALOG_TOKEN = "${CATALOG_TOKEN}" }  # the oracle only

[[calibration]]                             # Orbit; one per added case or changed default
name = "missing-summary"                    # lowercase slug: calibration/missing-summary/
expect = { reward = [0.4, 0.6] }            # numbers at any depth: exact or [lo, hi]
# expect_validation = { reward = 1 }        # validation/'s instead; default expect
```

`[agent].workdir`, when relative, is below the agent's home, so a Task need not spell its
home per OS; it must be a directory when the agent starts, and stages keep their own
directories. Every destination at which the instruction requires a deliverable file must
equal or lie in a declared `artifacts` path, or match a declared glob, and the commands and
examples in `instruction.md` write to that same destination.

### Artifact copying

`artifacts` accepts file paths, directory paths, and globs such as `*.sgf` or `**/*.json`; a
relative path is below the directory the agent starts in. A table adds `exclude`, patterns
matched as `tar --exclude` matches them, and `destination`, a relative path below the
episode's `artifacts/` where the Host keeps the copy. A verifier receives every copy at its
source path.

Orbit copies each match by its actual type and skips links, missing paths and copy
failures, leaving the score to the verifier. It follows no link anywhere on an artifact's
path, since one the agent made could point at a file only the framework may read. An
artifact cut off at 100,000 entries or 64 directories deep fails a separate verifier's
Episode as a Task error, because scoring part of an output gives a wrong score rather than a
low one.

A separate verifier receives the artifacts through the Host, or as [views](#volumes); a
shared or snapshot verifier reads them where the agent left them. Run-level
`artifacts.collect`, `"none"` by default or `"host"`, decides only whether the episode keeps
a copy. A separate verifier's image holds no candidate answers. A Task that grades links as
the agent left them uses shared or snapshot verification, and one that grades live state,
such as a running service, shared verification or
[collect hooks](#collecting-runtime-state).

### Collecting runtime state

State that lives only while the solver runs, such as a database's contents or a service's
counters, reaches any verifier through `[[verifier.collect]]`: hooks, commands that write it
into files an artifact declares or a shared or snapshot verifier reads. They run in the
solver, in the order written, where the agent starts, with `[environment].env`, as root or
`user`, each time the agent's work is about to be verified: after each turn a validation
round follows and after the last, before artifacts are copied or the solver is saved. A hook
that fails, exits non-zero or runs past `timeout_sec` is recorded and the next one runs; a
file it did not write is the verifier's to score, so the Episode never fails for it. A
solver put back to the agent's last submission keeps what that round's hooks wrote, and they
do not run again.

### Volumes

An artifact named by an absolute path, without a glob, that is a directory in the solver's
image is a volume where the Provider mounts volumes
([Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#volumes)): a
filesystem of its own from the solver's start, which the solver's snapshot keeps and of
which every Sandbox that snapshot serves, such as a verifier, mounts a view of its own.
Output of tens of GB thus reaches a separate verifier without crossing the Host; where no
view serves it, it is copied. `storage_mb` counts what the Sandbox writes there. The agent
can empty a volume's directory but not remove, rename or replace it, so
`rm -rf out && mkdir out` fails at the `rm`, a hard link across it fails and a move across
it copies; a Task's instruction says so where it matters.

### Verification topology

`[verifier].environment_mode` says where the verifier runs:

- `shared`: in the solver's Sandbox, with its resources. It sees the solver's whole machine,
  processes included, and what it does changes the solver.
- `snapshot`, Orbit's: in a new Sandbox booted from a snapshot of the solver, with resources
  of its own. It sees the solver's whole disk but none of its processes, and nothing it does
  reaches the solver.
- `separate`: in a new Sandbox of the verifier's image, with resources of its own. It sees
  only the declared artifacts, some as [views](#volumes) of the solver's snapshot.

Verification is shared unless `environment_mode` or `[verifier.environment]` says otherwise:
the table alone means `separate`, so `snapshot` is always written out. A verifier of its own
has the `[verifier.environment]` resources, or the solver's when that table is absent. A
separate verifier's image is `[verifier.environment].image`, a Linux container built from
`tests/Dockerfile`, or else the solver's
([Verifier images](sandbox-image.md#verifier-images)).

A snapshot verifier suits verification that needs all the solver left, such as tens of GB of
checkpoints, and more than the solver had, such as more GPUs to train with: a shared one
cannot have other resources and can change the solver, and a separate one gets only the
declared artifacts. Its image is the solver's snapshot, so its `[verifier.environment]`
takes no `image`, `build_timeout_sec` or `build_secrets`, and a `tests/Dockerfile` fails.
A verifier on the agent's disk, shared or snapshot, runs among programs the agent could change
([Security](security.md#what-is-not-defended-against)).

### Resources and network

`[environment]` describes the solver's machine; a Task never names a Provider.
`[agent].network_mode` applies to the evaluated agent and the oracle: `no-network`, the
default, reaches only the Gateway, `allowlist` also the declared hosts, `blocklist` every
public host but the declared ones, `public` everything. A host entry `pypi.org` is that host
alone, `*.pypi.org` that host and every name below it, and an address or CIDR range a client
connecting to that address; an entry reaching the Host itself fails, because the traffic of
either list leaves from the Host.

Both lists go through the Host's egress proxy, which every command's proxy variables and a
desktop's system proxy name, so they carry TLS from clients that honor those settings, such
as `pip`, `git` over HTTPS and a browser, and never plain HTTP, raw TCP, UDP or `ssh`. An
allowlist admits names, never the addresses they resolve to. A blocklist also refuses a name
that resolves to a blocked, private or Host address, so a host on a private network takes
an allowlist, and it does not block a mirror of what its hosts serve
([Security](security.md#2-egress-is-a-decision-made-in-our-code)). An open network can hand
the agent its answer, so `orbit lint` warns when the agent's network is `public` or
`blocklist` and `[metadata].network_justification` gives no reason, for whoever reviews the
Task to check; the quality standard owns network-policy selection.

`[verifier].network_mode` and its hosts are the verifier's network, and
`[verifier.validation]`'s that of [validation rounds](#validation), in every topology. The
default is `public`: a verifier runs the Task's trusted code, which often needs what the
agent may not reach. Under `no-network` a verifier still reaches the Gateway, so its
[Judges](verification.md#judge-tools) work. Setup, the Harness's installation and image
builds have the network, as the Task's trusted preparation and ours.

`[environment]` resources are the whole Sandbox's, the same on every Provider so that scores
compare. The image's own processes, such as a GUI base's desktop, share them with the agent,
so a GUI Task leaves an agent CLI room above the desktop.

- **Every Sandbox has a disk of 16 GiB over its image unless its Task says otherwise.**
  `storage_mb` is what its own processes, setup, the Harness's installation, the agent and
  the verifier can write over the image together. A write past it fails with "No space left
  on device" and the Episode goes on, as on a full disk. A snapshot verifier must have room
  for the solver's saved files. Replacing a file across rounds uses space for the current
  copy. Writing a temporary file before renaming it over the old one needs room for both
  ([Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#writable-storage)).
- `memory_mb` also holds files in memory, such as a tmpfs, and, under shared verification,
  the verifier. The Host's swap never adds to it, so a Task gets the same memory on every
  Host; a guest that pages to its own disk, as Windows and macOS do, keeps its paging. A
  Linux Sandbox's `/dev/shm` holds half of it, as on a Linux machine of that memory. A
  Sandbox lost to its memory ends its Episode
  ([Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#memory)).
- A container Sandbox holds about 16,384 tasks, processes and threads together, so a
  runaway fork fails there with `EAGAIN`, as on a machine out of processes, rather than
  filling the Host's process table; a VM's or microVM's tasks are bounded by its memory
  ([Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#processes)).

### GPUs

`gpus` is a count of whole NVIDIA GPUs. `gpu_types` lists the models the Task accepts, any
one of which will do, by names such as `H100`, `L40S` or `RTX-PRO-6000`; without it every
model is accepted. A Task that runs only on some models names them: one rendering with RTX
cameras, for instance, needs RT cores, which an H100 lacks. A name accepts a GPU whose
model, as `nvidia-smi` reports it, contains the name's words in order, ignoring case and
punctuation, so `A100-80GB` accepts `NVIDIA A100-SXM4-80GB` and `A10` accepts no A100. Every
Provider gives a Sandbox only accepted models, or refuses it before any Task code runs,
because a failure on another model would be scored as the agent's
([Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#gpu-models)).

`gpu_memory_mb`, which requires `gpus`, is the device memory in MiB the Sandbox needs on
each of its GPUs, each process's CUDA context included
([Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#gpu-memory) gives
its size). By default the Sandbox holds each GPU whole and this value sets a minimum
capacity. Only an operator who enables sharing lets the Provider treat it as a share.
In that mode, size memory pools explicitly because the Sandbox still sees the entire
device. [GPU memory](sandbox-image.md#gpu-memory) explains the limits of isolation.

### Nodes

`nodes` is how many machines the Sandbox spans, each of the size above, for work one
machine cannot hold, such as training across sixteen GPUs. Every node runs the same image
under the same account, sudo and network policy; the agent works on node 0. The nodes are
named `node0` to `node<N-1>`, also their hostnames, and reach one another on a network of
their own that reaches nothing else, or over a faster fabric the Provider gives them, such
as InfiniBand. `ORBIT_NODES` lists the names, `ORBIT_NODE_RANK` is each node's number, and
the agent's first prompt names the nodes.

As on a cluster, `ssh NODE COMMAND` runs a command on another node, for the agent's account
and for root, without a password, so the image needs no ssh of its own and `scp`, `rsync`,
`mpirun`, `pdsh` and DeepSpeed's launcher work. A session there gets the image's variables
and the node's, not the Task's `env` tables. `/shared` is one directory every node sees,
where every file is the agent account's. Each node sees the same read-only inputs
declared in `[[environment.mounts]]`. Other paths and `storage_mb` are local to each node.
Put a program in `/shared` or on every node:

```bash
cp train.py /shared/
ssh node1 torchrun --nnodes=2 --nproc-per-node=8 --rdzv-backend=c10d \
    --rdzv-endpoint=node0:29400 /shared/train.py &
torchrun --nnodes=2 --nproc-per-node=8 --rdzv-backend=c10d \
    --rdzv-endpoint=node0:29400 /shared/train.py
```

`/shared` is a shared file system, not a local disk: a file another node creates may take a
while to appear, so wait for it rather than assume it, and appends from several nodes to one
file can be lost.

A verifier's `nodes` is its own, one unless its table names more; a verifier without a table
spans the agent's. A snapshot verifier boots each node from the agent's node of the same
number, so it spans no more nodes than the agent, and a verifier booted from the agent's
snapshot or viewing its volumes sees the agent's `/shared` read-only, as the agent left it.
A Provider that cannot join machines into one Sandbox refuses a Task that names more than
one node before anything starts
([Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#provider-ids-and-profiles)).

### Container features

A container Sandbox lacks some kernel features, as containers do, because each widens what
its code can reach of the kernel it runs on. `container_features` names the ones a Task
needs, each at most once, by what root in the Sandbox can then do; setup and, unless
`[verifier].user` names another account, verification run as root, and the agent becomes
root with `[agent].sudo`:

| Name | Root in the Sandbox can |
|---|---|
| `nested_containers` | run a container engine installed in the Sandbox, such as Docker, and start containers with it |
| `perf` | open software performance events on its own processes with `perf_event_open`; hardware counters depend on the machine |
| `bpf` | create eBPF maps and load eBPF programs with `bpf`; which program types load depends on the kernel |
| `io_uring` | set up and use `io_uring` instances |
| `fuse` | open `/dev/fuse`, through which a program serves a file system; mounting that file system takes `mount` too |
| `raw_sockets` | open raw and packet sockets, as `ping` and packet capture do |
| `user_namespaces` | create user namespaces, as rootless container engines and browser sandboxes do |
| `mount` | mount file systems, such as a tmpfs, and create mount namespaces |

A Task names features, never a Provider or runtime. A Run gives each Sandbox only a
Provider that gives every feature it names, refuses to start when none it may use does
([Provider selection](sandbox-image.md#provider-selection)), and widens a Sandbox only for
the features it names, so a Task that names none runs as isolated as its Provider runs any
container. A separate or snapshot verifier names its own in `[verifier.environment]`, or
takes the solver's when that table is absent. A VM has a kernel of its own, so naming a
feature for a VM image fails. Which Provider gives which feature is in
[Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#container-features).

### Variables

The `env` tables set environment variables for the Task's commands, and a Run's
`[agent.env]` for its agent's:

| Table | Received by |
|---|---|
| `[environment].env` | setup, the agent and the oracle, and, under shared verification, the verifier of `tests/` and of validation rounds |
| `[verifier].env` | the verifier, of `tests/` and of validation rounds alike |
| `[verifier.environment].env` | a verifier of its own, instead of `[environment].env` |
| `[verifier.validation].env`, `[verifier.validation.environment].env` | the verifier of validation rounds, over the two above |
| `[solution].env` | the oracle |
| `[[environment.mcp_servers]].headers` | the agent's MCP client |
| the Run's `[agent.env]` | every command of the agent's turns |
| the `headers` of the Run's MCP servers | the agent's MCP client |

A verifier of its own without `[verifier.environment]` receives `[environment].env`, as it
takes `[environment]` whole. `[verifier].env` and `[solution].env` win over the table
beneath them, and a variable the framework or the Harness sets for a command wins over every
table. Names beginning with `ORBIT_` are the framework's: no table sets or refers to one.

A value is a literal or a whole-value reference, `${NAME}` or `${NAME:-default}`; `${...}`
inside other text stays as written. References resolve from the checkout's `.env`
(`ORBIT_ENV_FILE` overrides) and nothing else, so a variable only exported in the operator's
shell never reaches a Sandbox by accident; an empty value counts as unset. `run`,
`calibrate` and `reverify` resolve every selected Task before any image is built, Sandbox
started or model called, and fail naming each Task's missing variables. Values reach each
command through the guest service, never through an image, a Sandbox's configuration or a
Host command line, so every Provider and OS receives them alike.

A variable is a credential when its name, or the name it refers to, contains `KEY`,
`SECRET`, `TOKEN` (not `TOKENS` or `TOKENIZER`), `PASSWORD`, `CREDENTIAL` or `AUTH`. A
`task.toml` is committed, so a credential is written `${NAME}` with no default and its value
lives in the `.env`: `orbit lint` fails a literal or a default, as it fails a `${...}`
inside other text, and so does loading a run configuration's `[agent.env]`. Credential
values are redacted from every record of the episode ([Trace](trace.md)) but artifacts,
which are the agent's output and copied exactly; a value made only of digits or a boolean
word (`true`, `false`, `yes`, `no`) is too common to replace and is not redacted. The
RunLock records each variable's name, source and table, never its value.

A Run gives the agent of every Task variables of its own in `[agent.env]`, for keys an
experimenter wants the agent to use:

```toml
[agent.env]
WANDB_API_KEY = "${WANDB_API_KEY}"
WANDB_MODE = "online"
```

Only the agent's commands receive them, and a name that one of the Task's tables also sets
fails resolution, so one name never holds two values in an episode. No table carries a
model, Judge or Provider key of the Host: a value equal to one fails resolution
([Security](security.md#3-provider-credentials-stay-on-the-host)).

## environment/

The image is the reproducible initial computer state supplied to the agent. Start from the
Orbit base matching the Task OS and Sandbox kind (macOS has none: name a Tart image, as
below), then add every stable dependency, service, file, permission, and piece of initial
state the Task requires. The Linux bases are:

- container: `ghcr.io/agentslastexam/container-ubuntu22-base` (Ubuntu 22.04), for `FROM`;
- VM: `ghcr.io/agentslastexam/vm-ubuntu24-base` (Ubuntu 24.04), a VM disk for
  `[environment].image`.

Name an exact version, such as `:0.1.3`, never `latest`; `orbit new-task` writes the
container base's current version, and `orbit lint` warns about a registry `FROM` or `image`
with no tag or `latest`. A Task keeps building from the version it names until its author
moves it ([Sandbox image](sandbox-image.md#versions)).

The submitted initial environment must be reproducible from `environment/`; an exploratory
Sandbox snapshot is not Task source. `build_timeout_sec` bounds the Task's own build and is
independent of the image's identity, so changing it rebuilds nothing. A failed build
normally reports its log and last lines. Orbit withholds output from builds with secrets.

`build_secrets` in `[environment]`, `[verifier.environment]` or
`[verifier.validation.environment]` requests [build secrets](sandbox-image.md#build-secrets)
for that table's own Dockerfile. Each ID may appear once. A different Dockerfile must
request its own secrets even if it inherits other settings.

For large read-only inputs the agent needs while working, put the files in
`environment/assets/` and declare a directory in `task.toml`:

```toml
[[environment.mounts]]
source = "assets/training"
target = "/data"
```

For a dataset used by several Tasks, set `source = "shared/training"` to use the
repository's `shared/training/` directory. The agent reads `/data` from startup. Write checkpoints and caches elsewhere. Keep the
ordinary asset workflow, including when running on a cluster. See [runtime inputs](task-assets.md#runtime-inputs)
for placement and visibility. A BuildKit mount lasts only for its Dockerfile instruction.

```dockerfile
FROM ghcr.io/agentslastexam/container-ubuntu22-base:0.1.3

COPY --chmod=0755 install.sh /tmp/install.sh
RUN /tmp/install.sh && rm /tmp/install.sh
COPY --chmod=0644 corpus.json /home/user/input/corpus.json
```

A VM image is built by a script on the base `[environment].image` names. A Linux VM Task
names `image = "ghcr.io/agentslastexam/vm-ubuntu24-base:0.2.1"` and provides
`environment/build.sh`:

```bash
#!/usr/bin/env bash
set -euo pipefail
apt-get update
apt-get install -y --no-install-recommends sqlite3
install -d -o user -g user "$ORBIT_HOME/output"
```

A Windows Task names `os = "windows"` and
`image = "ghcr.io/agentslastexam/vm-windows10-base:0.1.5"`, whose base includes WinGet and
Chocolatey, and provides `environment/build.ps1`:

```powershell
$ErrorActionPreference = 'Stop'
choco install -y 7zip --no-progress
if ($LASTEXITCODE -ne 0) { throw "7zip installation failed: $LASTEXITCODE" }
Copy-Item .\input.txt "$env:ORBIT_HOME\input.txt"
```

`orbit prepare TASK` runs the script in a temporary VM of the base as root (Administrator on
Windows), with the network open, in a copy of `environment/` less `setup/` and with
`ORBIT_HOME` set to the agent's home, and keeps the VM's disk as the Task's layer on the
base ([VM preparation](sandbox-image.md#vm-preparation)). The copy's files are not
executable ([Permissions](sandbox-image.md#permissions)), so the script runs a helper
through its interpreter, `bash install.sh` rather than `./install.sh`. A Linux or Windows
base must already have the `[agent].user` account, and its root filesystem in the last
partition of its disk, which Orbit extends over a Sandbox's disk. Pin package versions where
supported, check native command exit codes, and suppress installer reboots, since Orbit owns
shutdown; copy what the Task needs out of the build directory, which is removed, and set the
owner of what the script writes for the agent. The build is cached by base, builder, and
every file staged.

A macOS Task (`os = "macos"`) builds the same way on the Tart image `image` names, with
`environment/build.sh`, which may create `[agent].user` with its home at `$ORBIT_HOME`;
what the image and that account need is in the
[macOS guide](../guides/macos-orchard.md#choose-an-image).

## environment/setup/

`environment/setup/` is optional framework-controlled initialization executed after the
Sandbox starts. It is never part of an image build. Use it only for state that must vary by
episode: reset mutable data, generate per-episode values, create writable copies, or start
services that depend on dynamic state. Stable installation and configuration belong in the
image.

Setup runs under the framework's privileged identity, and the solver and oracle under the
agent's ([Permissions](sandbox-image.md#permissions)). Image and setup code set the
ownership and the write and execute permissions they need instead of relying on Host modes.

## instruction.md

`instruction.md` is the evaluated-agent instruction, used verbatim. Its input and output
paths refer to the declared initial environment and artifacts. Use literal Sandbox paths:
`/home/user/...` on Linux, `/Users/user/...` on macOS and `C:\Users\user\...` on Windows.
Orbit does not add or rewrite a workspace prefix.

## Skills and MCP servers

Skills and MCP servers are optional. Add them only when the Task concept or expert feedback
explicitly requires a specific Skill or MCP server; never depend on ambient Host
configuration. A Task's own are part of its image, so the image's identity covers them: put
their files below `environment/` and have the image build place them.
`[environment].skills_dir` is an absolute directory in the image holding one directory per
Skill, which the Harness copies to the agent's skills directory before the agent starts.

`[[environment.mcp_servers]]` uses `name`, `transport`, `command`, `args`, `url` and
`headers`. A `stdio` server is a program in the image; one that needs its own directory or
variables starts through a wrapper script there. A `streamable-http` URL must be reachable
under `[agent]`'s network, which Orbit checks before any Sandbox exists: under `allowlist`
or `blocklist` that means `https`.

`headers` belongs to a `streamable-http` server. Unlike an `env` value, a header holds
`${NAME}` or `${NAME:-default}` anywhere in its text, so `Bearer ${SEARCH_TOKEN}` works;
references resolve as [Variables](#variables) describe, for an agent's run only. A
credential header (`Authorization`, `Cookie`, or a name that marks a credential) holds only
references with no default, after at most an auth scheme, and needs `https` unless the
server is on the Sandbox's loopback. The Harness writes the resolved value into the agent's
own MCP configuration, where the agent can read it, so give the server a credential scoped
to this use. A value holding text an agent CLI would expand there, such as `$` or `{{`,
fails before any Sandbox exists rather than arriving changed.

An operator can add Skills and MCP servers for a Run without rebuilding the image. They
replace a Task's of the same name, and the RunLock records what the Run used
([Security](security.md#8-agent-resources-are-declared-not-discovered)). A Run's remote
server takes `headers` under the same rules, resolved with its `[agent.env]`, so a token it
needs lives in the `.env`, not in the server's file; the RunLock names each header and where
its value came from, never the value.

## tests/

`tests/test.sh` (`tests/test.ps1` on Windows) evaluates the final outcome and writes
`reward.json` to the verifier directory ([Result](verification.md#result)). The verifier's
implementation conventionally lives in `tests/verify.py`. Orbit uploads the whole directory
to a stage directory the agent cannot read and runs the entry there, with `ORBIT_STAGE_DIR`
naming it: stage code uses relative paths, and solver outputs their literal absolute paths.

Before the entry starts, Orbit sets `ORBIT_VERIFY_PYTHON` to a Python 3.12 or later that
imports `orbit_verify` ([Runtime](verification.md#runtime)): the image's own when it has
one, since that is where the Task installs what `verify.py` imports, and otherwise the
framework's. Orbit neither installs Python into the image nor replaces the solver's default
interpreter. The Linux and macOS entry is:

```bash
#!/usr/bin/env bash
set -euo pipefail
exec "$ORBIT_VERIFY_PYTHON" verify.py
```

The Windows entry is:

```powershell
& $env:ORBIT_VERIFY_PYTHON .\verify.py
exit $LASTEXITCODE
```

The agent's model session is closed once its last turn ends, so a `tests/` that runs the
agent's program cannot use it ([Security](security.md#5-answers-are-absent-not-hidden)).

## validation/

Research-style Tasks split their data as machine learning does. What `environment/` gives
the agent is its training data, to use as it likes. `validation/` is the validation set: its
results reach the agent between turns. `tests/` is the test set, run once at the end and,
beside a validation set, never shown to the agent. An agent that sees the score it is
finally ranked by can overfit to it, round after round; one that sees only a validation
set's cannot overfit to the test set except through what the validation set shares with it.

`validation/` has the contract of [`tests/`](#tests): its entry writes `reward.json` and
optionally `verification.json` and [`feedback.md`](verification.md#feedback), and may use
`orbit_verify` and Judges. It is staged only when it runs, in a stage directory of its own,
and the agent never sees it unless the Task shows it, as below.

`[agent].validation_rounds`, `N`, is how many results of the stage that validates the agent
receives; run policy may replace it with another number. The agent then works in up to
`N + 1` turns: each turn but the last ends with that stage scoring the state it left and
the agent resuming with the result, and `tests/` scores the last turn's state once. The
agent submits by ending its turn, its program finishing normally; a turn that a timeout, a
limit or a failure ends is the last and submits nothing, so `tests/` scores the last
submission or, before any, the state the agent stopped in. `[agent].timeout_sec` covers all
turns, and nothing between them spends it. Between turns the Sandbox is saved and a new one
booted from it without setup: its disk survives, but no tmpfs, desktop session or process,
the agent's or one setup started, so a `tests/` of a Task with rounds relies on no process
setup started. The framework tells the agent how its rounds work; what its work is checked
against is the instruction's to say ([Episode
protocol](episode-protocol.md#validation-rounds)).


Rounds run in `[verifier]`'s verifier unless Orbit's `[verifier.validation]` says otherwise,
since a round often needs less, or other things, than the final score: a shorter limit, a
smaller Sandbox, a sealed network. The rounds share `collect` and
[Judge defaults](verification.md#judge-tools) with `tests/`. For other `[verifier]` keys,
a key replaces, a table merges key by key and `env` variable by variable, and a network
replaces the inherited one whole. A placement drops what it cannot use, so a shared one
takes no environment and a snapshot one no image, and an environment declared over a
shared verifier makes it separate. A separate one runs the image
`[verifier.validation.environment].image` names, one `validation/Dockerfile` builds, or the
one it inherits ([Verifier images](sandbox-image.md#verifier-images)). A shared round runs
in a Sandbox booted from the agent's snapshot, without sudo, since the agent goes on from
that state. Each round receives the agent's trajectory so far
([Verification](verification.md#trajectory)).

With `[verifier.validation] visibility = true`, the agent works beside a copy of the stage
that validates, which it can read but, without sudo, not change, at `/opt/validation`
(`C:\validation` on Windows), and the instruction says where it is: a validation set the
agent may study, its data and how it is scored, as a researcher studies one. A verifier
always runs its own copy, so the agent's reaches no score.

A Task without `validation/` validates with `tests/` in the verifier of validation rounds,
so a Task whose data cannot be split still gives its agent results between turns, though
that agent sees the score it is ranked by and can overfit to it; its RunLock records that
`tests/` graded the rounds ([Trace](trace.md#verification-result)). Run policy can give
rounds to any Task, so a Task whose test set must stay unseen has `validation/`.

Rounds need a Harness that resumes its native session: a Run that gives rounds to one that
cannot, such as the `computer-use` policy Harness, is refused before provisioning. Each
round costs a save of the agent's Sandbox, a verifier run and a boot. A Task with
`validation/`, or with `[agent].validation_rounds` above 0, needs a Provider with snapshots
to [calibrate](#calibration).

The agent's model session is closed between turns, and no credential file stays on the disk
a round saves. A round's verifier on the agent's disk, shared or snapshot, runs whatever
the agent left there with the rounds' network, and with `[agent].sudo` the agent can have
left something that writes the round's reward and feedback. Only the round's reward,
status and feedback text reach the agent
([Security](security.md#5-answers-are-absent-not-hidden)). What that feedback reveals is the
author's decision: a score alone, the cases that fail, or a diagnosis. Whatever it says, the
agent can use, so it must not hold what `tests/` checks for if the test set is to stay
unseen.

## calibration/

Calibration cases are known final states with the scores each must receive, as a grader
reads anchor essays before marking: when `tests/` changes, `orbit calibrate` shows at once
whether every case still scores as declared, and reviewers can judge the cases and their
expected scores without running anything. An attempt to cheat is a case like any other,
expected to earn 0. `[[calibration]]` is a top-level table, one entry per case, each with
its `calibration/<name>/` directory.

```toml
[[calibration]]
name = "missing-summary"                    # runs calibration/missing-summary/
expect = { reward = [0.4, 0.6] }            # a closed interval

[[calibration]]
name = "hardcoded-output"
expect = { reward = 0 }

[[calibration]]
name = "solution"                           # replaces the default { reward = 1 }
expect = { reward = [0.0, 0.05], speedup = [0.95, 1.05] }
```

Every Task has the case `solution`, its reference solution in `solution/`, which expects
`{ reward = 1 }`; an entry of that name only replaces the expectation. An open-ended Task
whose reference solution is its baseline rather than a full-marks answer declares what that
baseline earns, as the last entry above does
([Task quality standard](task-quality-standard.md#3-evaluate-evidence-fairly)). Any other
`name`, a lowercase slug unique among the entries, is the directory `calibration/<name>/`,
whose `solve.sh` (`solve.ps1` on Windows) supplies the case's final state, by running a
solution or by writing that state from reference data it carries. It runs as the oracle,
with `[solution].env`, and like `tests/` it is absent while an evaluated agent works.
`calibration/` holds only such directories, and one without an entry fails the Task as it
loads. To check that the start state earns nothing, declare a case whose `solve.sh` does
nothing and that expects `{ reward = 0 }`.

`expect` includes `reward`. Each value is a number the result must equal, or `[lo, hi]`, a
closed interval it must lie in. Orbit compares `reward` with the
[stored reward](verification.md#result). An exact expected reward must fit the Task's
`[verifier].reward_decimals`. A reward interval must contain at least one value at that
precision. These rules apply to both `expect` and `expect_validation`.

Any other key names a number of the Episode's Verification Result, so a measured value
takes an interval. A table names an object of the result. Its keys name the numbers and
objects within it. For example,
`gap_closing.reward = [0.84, 0.88]`, the same as `gap_closing = { reward = [0.84, 0.88] }`,
checks the `reward` inside `gap_closing`, an ordinary number. A missing path, one through a
value that is not an object, or a value that is not a number fails the case. No key holds a
`.`, so that a path is never ambiguous, and no table is empty.

A Task that validates, with `validation/` or with `[agent].validation_rounds` above 0, also
checks the stage that validates in every case: `orbit calibrate` runs it once on the case's
final state, before `tests/` scores it, with no turn after it. `expect` applies to both,
unless an entry's `expect_validation`, by the same rules, says what `validation/`'s result
must be; it is refused without `validation/`. Under shared verification `tests/` then runs
in a Sandbox booted from the oracle's snapshot, as after a round, and sees no process the
oracle left running ([Episode protocol](episode-protocol.md#calibration)).

## Harbor compatibility

Orbit also reads these Harbor keys and files, with Harbor's meaning, so that a Harbor Task
loads with few edits. They are not part of Orbit's format: a new Task uses the form the
sections above describe.

- No `schema_version`, or Harbor's `1.<n>`, reads a Harbor Task, with a warning and
  `task.harbor` in the RunLock; a root-level `version` is `schema_version`.
- Without `[task].name`, a Task is `<repository>/<folder>`; a name may use capitals and `.`.
- A Harbor Task's agent runs as `root` on Linux unless `[agent].user` names another account.
- A Harbor Task's containers run `sh -c "sleep infinity"` in place of their image's command.
- `docker_image` is `image`, in `[environment]` and `[verifier.environment]`.
- `[environment].workdir` is where the agent starts, unless `[agent].workdir` names another,
  and where `tests/` and `validation/` run; a verifier's own table's `workdir` replaces it.
- `[environment.healthcheck]` runs its `command` after setup with Docker `HEALTHCHECK`'s
  semantics; Orbit's form is a setup that starts the service and waits until it is ready.
- `network_mode` or `allow_internet` in `[environment]` is both phases' default, and in
  `[verifier.environment]` that of a verifier of its own; a phase's own mode wins.
- Harbor's names for GKE accelerators, such as `nvidia-tesla-t4`, are `gpu_types` names.
- `reward.txt`, holding one number, is read as a `reward.json` of `reward` if there is none.
- A `[[verifier.collect]]` entry's `service` may be `main`, the agent's Sandbox.
- An MCP server's `transport` may be `sse`, the default when omitted, with
  `streamable-http`'s rules, and `http` means `streamable-http`
  ([Harnesses](../../packages/orbit-run/src/orbit/run/harnesses/README.md#mcp-transports)).

Nothing in Orbit replaces Harbor's multi-step Tasks (`steps`, `multi_step_reward_strategy`),
compose sidecars (an artifact's `service`, a collect hook's other than `main`) or TPU
selection (`tpu`): a Task that sets one of these keys fails to load, and `orbit lint`
refuses a `docker-compose.yaml`. An origin belongs in `[metadata]`, so there is no
root-level `source`.

These values differ from Harbor's:

- `cpus` is 2, `memory_mb` 8192 and `[agent].timeout_sec` 1800, so that scores compare
  across Providers, where Harbor leaves the size to its backend and sets no time limit.
- `[agent].user` is `user`, not the image's `USER`; `[agent].network_mode` is `no-network`,
  not `public`; `build_timeout_sec` is 3600, not 600.
- `os = "windows"` is a VM with `.ps1` entries, where Harbor's is a container with `.bat`.
- A collect hook without `user` runs as root, not the image's `USER`.
- `artifacts` may be globs, and nothing undeclared is collected, where Harbor always
  collects `/logs/artifacts`.
- `${NAME}` resolves from the checkout's `.env`, not the process environment, and an empty
  value counts as unset.
- A `skills_dir` that does not exist fails the Episode.
- `tests/Dockerfile` without separate verification fails, where Harbor ignores it.
- `gpu_types` holds at least one name and requires `gpus`, and every Provider honors it.
- `allowed_hosts` and `blocked_hosts` refuse entries that reach the Host.
- Only `reward`, a number from 0 through 1, is scored ([Result](verification.md#result)).
