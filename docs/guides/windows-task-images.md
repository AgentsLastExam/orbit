# Windows Task images

A Windows Task deploys its software and configuration in `environment/build.ps1`. Orbit
builds the image once and starts each episode from a fresh copy of it.
The [offline software rules](../specs/task-assets.md#offline-software) decide whether to
install software directly or prepare offline assets. Windows software that needs
repackaging should become an MSIX; a suitable unattended offline installer is used as it is.

## Define and build the image

Declare the published Orbit Windows base in `task.toml`; an absolute path to a local copy of
a base works too:

```toml
[environment]
os = "windows"
image = "ghcr.io/agentslastexam/vm-windows10-base:0.1.5"
```

Keep software materials under `environment/assets/softwares/<software_id>/` and deployment
scripts in `environment/`. `build.ps1` deploys from those local files only, never from
another Task, a Host installation or a browser session, checks every native command's exit
code and applies the Task's configuration
([Windows build rules](../specs/task-authoring.md#environment)). Stable installation belongs
here; only per-episode initialization belongs in `environment/setup/`.

`orbit prepare TASK` runs the build in a temporary VM of the base and keeps its disk as the
Task's image, which later runs reuse until the base, the framework, the builder or a build
input changes.

## Prepare an MSIX asset

1. Reuse a compatible package if there is one. Otherwise acquire and install the software
   in a separate preparation VM, recording the official source, version and acquisition
   steps.
2. Package it with the MSIX Packaging Tool or the Windows SDK's MakeAppx, with the signature
   and public certificate its deployment needs and no credentials or signing private keys.
3. Save the package and its offline dependencies in the Task's software asset directory,
   with a short README giving their hashes, the compatible base, deployment requirements
   and test results.
4. Deploy it unattended from `environment/`: install or register the MSIX for the agent's
   account, or use a tested native recipe that reproduces its registry, service and
   dependency setup; unpacking an MSIX is not enough. An overlay keeps Windows permissions
   and package restrictions, so configure writable paths explicitly.

Keep Task-specific configuration out of the reusable package, publish it as the
[asset contract](../specs/task-assets.md) says, and share software only where its license
permits.

## Check the Task

From the Orbit checkout, run against a complete Task:

```bash
uv run orbit lint /absolute/path/to/task
uv run orbit prepare /absolute/path/to/task
uv run orbit calibrate /absolute/path/to/task
```

On a fresh base, check that deployment runs unattended from the declared inputs alone. As
the agent's account, which does not have the build's privileges, test the GUI and CLI
workflows the Task needs: create, modify, invoke child tools, save and reopen. Qualify a
GUI Task with the visual agent it is meant for
([image contract](../specs/sandbox-image.md)).
