"""What a Provider does in a VM's guest through guestd, whatever hosts the VM.

A VM boots an operating system of its own, so each start has to find out what the guest is
and get it ready before Task code runs: read the account and desktop guestd reports, wait
for a desktop that has drawn something, on Windows check both tokens, and extend the root
filesystem over the disk its Provider sized, leaving the agent the storage the Task asks for.
Each operation here goes through guestd alone, so it is the same on a QEMU runner and on a
cloud VM; how a VM is booted, reached and stopped stays with its Provider. So are a VM's
volumes as the guest mounted them, and the views of a snapshot's volumes a separate verifier
mounts from a copy of the snapshot's disk that its Provider attached once the guest was up.
"""

from __future__ import annotations

import asyncio
import json
import zlib
from collections.abc import Sequence
from pathlib import Path

from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.core.sandbox import SandboxRequest, SandboxRole
from orbit.core.taskspec import OperatingSystem
from orbit.run import guestd
from orbit.run.guestd.protocol import RESERVE_MB
from orbit.run.transport import GuestClient

__all__ = [
    "STORAGE_RECORD",
    "VIEW_DISK_NAME",
    "await_desktop",
    "extend_root",
    "fit_root",
    "is_blank",
    "mount_views",
    "mounted_volumes",
    "power_off",
    "read_guest_contract",
    "reset_windows_acl",
    "root_held",
    "root_path",
    "root_usage_mb",
    "root_writes_mb",
    "verify_windows_privileges",
]

MIB = 1024 * 1024
#: In a VM Sandbox's directory on the Host: what the snapshot it booted from holds over its
#: Task's image, and what its root held once it was ready, in MiB, from which a snapshot of it
#: counts what it holds.
STORAGE_RECORD = "storage.json"
#: Extend the Linux root partition and its filesystem to the end of the disk.
_LINUX_EXTEND = r"""
set -eu
systemd-repart --dry-run=no
/usr/lib/systemd/systemd-growfs /
"""
#: Extend C: to the end of the disk.
_WINDOWS_EXTEND = r"""
$ErrorActionPreference = 'Stop'
Update-HostStorageCache
$max = (Get-PartitionSupportedSize -DriveLetter C).SizeMax
if ($max -gt (Get-Partition -DriveLetter C).Size) { Resize-Partition -DriveLetter C -Size $max }
"""
#: The name by which a guest finds the copy of the disk of the snapshot whose volumes it
#: views: the disk's serial on QEMU, its device name on GCE.
VIEW_DISK_NAME = "orbit-view"


async def read_guest_contract(
    client: GuestClient, request: SandboxRequest
) -> tuple[str, str, bool]:
    """The agent account guestd names, its home, and whether the guest shows a desktop;
    refused unless the guest runs the Task's operating system for the Task's account."""
    health = await client.health()
    try:
        observed_os = OperatingSystem(str(health["os"]))
    except (KeyError, ValueError) as exc:
        raise ProviderCapabilityError("guestd health omitted a valid os") from exc
    if observed_os is not request.os:
        raise ProviderCapabilityError(
            f"task requests {request.os} but the VM image runs {observed_os}"
        )
    user = str(health.get("agent_user") or "")
    home = str(health.get("agent_home") or "")
    same_account = (
        user.casefold() == request.user.casefold()
        if observed_os is OperatingSystem.WINDOWS
        else user == request.user
    )
    if not same_account:
        raise ProviderCapabilityError(
            f"the VM disk was prepared for agent account {user!r}, but the Task names "
            f"{request.user!r}"
        )
    if not user or not home or not await client.exists(home):
        raise ProviderCapabilityError(
            f"guestd names {user!r} at {home!r} as the agent account, but that home is absent"
        )
    return user, home, bool(health.get("gui"))


def root_path(operating_system: OperatingSystem) -> str:
    """The guest's root filesystem: ``C:\\`` on Windows, ``/`` elsewhere."""
    return "C:\\" if operating_system is OperatingSystem.WINDOWS else "/"


async def root_usage_mb(client: GuestClient, operating_system: OperatingSystem) -> tuple[int, int]:
    """What the guest's root filesystem holds and has free for the agent, in MiB."""
    try:
        _, used, free = await client.disk_usage(root_path(operating_system))
    except Exception as exc:
        raise ProviderStartError(f"could not observe the VM's root filesystem: {exc}") from exc
    return -(-used // MIB), free // MIB


async def extend_root(client: GuestClient, operating_system: OperatingSystem) -> None:
    """Extend the guest's root partition and filesystem to the end of its disk."""
    if operating_system is OperatingSystem.WINDOWS:
        argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_EXTEND]
    else:
        argv = ["sh", "-c", _LINUX_EXTEND]
    code, stdout, stderr, _ = await client.exec(argv, timeout_sec=300)
    if code != 0:
        raise ProviderStartError(
            f"could not extend the VM's root filesystem: {stderr.strip() or stdout.strip()}"
        )


async def fit_root(
    client: GuestClient,
    operating_system: OperatingSystem,
    room_mb: int,
    storage: Path,
    written_mb: int,
) -> int:
    """Leave the agent ``room_mb`` free on the guest's root, Orbit's reserve holding the
    rest, and record in ``storage`` what the root holds then and ``written_mb``, what the
    snapshot it booted from holds; what the agent has free, in MiB.

    The reserve of the Sandbox a snapshot was saved from is freed first, as room, and the
    root is extended over its disk only where it is short of the room and the reserve, as on
    a fresh disk: extending costs a Windows guest seconds.
    """
    await client.release_reserve()
    used_mb, free_mb = await root_usage_mb(client, operating_system)
    wanted_mb = max(0, room_mb) + RESERVE_MB
    if free_mb < wanted_mb:
        await extend_root(client, operating_system)
        used_mb, free_mb = await root_usage_mb(client, operating_system)
    if free_mb < wanted_mb:
        raise ProviderStartError(
            f"the VM's root filesystem has {free_mb} MB free over its disk, and the Sandbox "
            f"needs {wanted_mb} MB: its root does not reach the disk's end, or its image "
            "holds more than it is made for"
        )
    (storage / STORAGE_RECORD).write_text(
        json.dumps({"written_mb": written_mb, "used_mb": used_mb})
    )
    return await client.reserve(room_mb)


def root_writes_mb(*, inherited: int, ready: int, used: int) -> int:
    """MiB still in use over the image on a private, writable VM disk.

    The ready reading includes both the guest's own files and the inherited writes.
    Subtract the former only. Deletions can release the inherited space, down to zero.
    """
    return max(0, used - max(0, ready - inherited))


async def root_held(
    client: GuestClient, operating_system: OperatingSystem, storage: Path, *, name: str
) -> tuple[int, int]:
    """What the root of the VM ``name`` holds over its Task's image and in all, in MiB.
    The latter sizes a disk made over it. Both exclude Orbit's reserve."""
    try:
        ready = json.loads((storage / STORAGE_RECORD).read_text())
        held_mb, ready_mb = int(ready["written_mb"]), int(ready["used_mb"])
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ProviderStartError(f"{name} has no record of its storage at ready: {exc}") from exc
    await client.release_reserve()
    used_mb, _ = await root_usage_mb(client, operating_system)
    return root_writes_mb(inherited=held_mb, ready=ready_mb, used=used_mb), used_mb


async def verify_windows_privileges(
    client: GuestClient, agent_user: str, request: SandboxRequest
) -> None:
    """Check actual tokens, including the default limited agent, before any Task code.

    A verifier runs no agent, and verification runs as Administrator, so in one only the
    framework's token is checked.
    """
    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "[int]([Security.Principal.WindowsPrincipal]"
        "[Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole("
        "[Security.Principal.WindowsBuiltInRole]::Administrator)",
    ]
    checks: list[tuple[str | None, bool]] = [(None, True)]
    if request.role is not SandboxRole.VERIFIER:
        checks.append((agent_user, request.sudo))
    for user, expected in checks:
        code, output, stderr, timed_out = await client.exec(command, run_as=user, timeout_sec=30)
        if code != 0 or timed_out or output.strip() != str(int(expected)):
            role = "framework" if user is None else "agent"
            required = "Administrator" if expected else "limited"
            raise ProviderCapabilityError(
                f"Windows {role} must run with a {required} token; rebuild the image "
                f"with the current Orbit framework and UAC enabled: {stderr.strip()}"
            )


async def await_desktop(client: GuestClient, timeout_sec: float = 300) -> None:
    """Block until the screen can be captured *and* something has been drawn on it.

    Capturing alone is not enough here, and that is the difference from the container
    backend. There, one command starts the X server and the session together, so a
    screenshot succeeds only once there is a session to photograph. A virtual machine
    boots them apart: X is listening seconds before the desktop paints, and a
    screenshot taken in between succeeds and returns a black rectangle. The first
    desktop guest reported "ready in 19s" and handed back exactly that.

    A blank screen is an unambiguous signal *at this moment* — nothing task-specific
    has run yet, so the only thing that could be on screen is the desktop's own
    wallpaper. It would not be a safe test later, once a task can legitimately fill
    the screen with one colour, which is why it lives here and not in ``screenshot``.

    Longer deadline than the container backend allows, because a virtual machine is
    booting an operating system rather than starting a process tree.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_sec
    last = "no screenshot was taken"
    while loop.time() < deadline:
        try:
            png = await client.screenshot()
        except Exception as exc:
            last = str(exc)
            await asyncio.sleep(2)
            continue
        if not is_blank(png):
            return
        last = "the screen is up but nothing has been drawn on it"
        await asyncio.sleep(2)
    raise ProviderStartError(
        f"this guest declares a desktop but none was ready within {timeout_sec:g}s ({last})"
    )


def is_blank(png: bytes) -> bool:
    """Whether an image is a single flat colour: a desktop that is up but has drawn nothing.

    Decoded here rather than in the guest, and without an imaging library. Asking the
    guest meant running Python in a process that has no display — the guest service finds
    one when *it* needs one, which does nothing for a command run beside it — so the check
    reported "nothing drawn" forever against a desktop that had painted twenty seconds in.
    The bytes are already on this side; nothing else was needed.

    A flat image compresses to almost nothing: every scanline is one filter byte followed
    by the same pixel repeated, so the decompressed stream holds only a couple of distinct
    values. Anything real holds hundreds.
    """
    data = bytearray()
    offset = 8  # past the signature
    while offset + 8 <= len(png):
        length = int.from_bytes(png[offset : offset + 4], "big")
        kind = png[offset + 4 : offset + 8]
        if kind == b"IDAT":
            data += png[offset + 8 : offset + 8 + length]
        elif kind == b"IEND":
            break
        offset += 12 + length
    if not data:
        return False  # unreadable is not "blank"; let the caller keep what it was given
    try:
        return len(set(zlib.decompress(bytes(data)))) <= 2
    except zlib.error:
        return False


_WINDOWS_ACL = """
$ErrorActionPreference = 'Stop'
$system = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$admins = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$users = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-545')
$owner = $admins
if ($agent) {
    $owner = [System.Security.Principal.NTAccount]::new($agent).Translate(
        [System.Security.Principal.SecurityIdentifier])
}
$items = @(Get-Item -LiteralPath $target -Force) +
    @(Get-ChildItem -LiteralPath $target -Force -Recurse)
foreach ($item in $items) {
    if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { continue }
    $inherit = [System.Security.AccessControl.InheritanceFlags]::None
    if ($item.PSIsContainer) {
        $acl = [System.Security.AccessControl.DirectorySecurity]::new()
        $inherit = [System.Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
    } else {
        $acl = [System.Security.AccessControl.FileSecurity]::new()
    }
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner($owner)
    foreach ($sid in @($system, $admins, $users)) {
        $rights = if ($sid -eq $users) { 'ReadAndExecute' } else { 'FullControl' }
        $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
            $sid, $rights, $inherit, 'None', 'Allow'))
    }
    if ($agent) {
        $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
            $owner, 'Modify', $inherit, 'None', 'Allow'))
    }
    Set-Acl -LiteralPath $item.FullName -AclObject $acl
}
"""


async def reset_windows_acl(client: GuestClient, target: str, *, agent: str | None) -> None:
    """Replace inherited ACLs on an uploaded tree; the agent may modify its own uploads.

    guestd writes the tree with Windows' inherited ACLs, which say nothing about who the
    upload was for; this resets them the way Linux uploads get their modes and owner.
    """
    target_literal = target.replace("'", "''")
    agent_literal = (agent or "").replace("'", "''")
    command = f"$target = '{target_literal}'; $agent = '{agent_literal}';\n"
    argv = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command + _WINDOWS_ACL]
    code, _, stderr, _ = await client.exec(argv)
    if code != 0:
        raise ProviderStartError(f"could not set upload permissions for {target}: {stderr.strip()}")


async def power_off(client: GuestClient, operating_system: OperatingSystem, *, name: str) -> None:
    """Ask the guest's operating system to power the VM off, a Linux guest's disk flushed
    first; ``name`` is the VM's, for the failure. It returns once the guest has the request,
    before the VM stops: the Provider waits for that and then closes its connections."""
    if operating_system is OperatingSystem.WINDOWS:
        command = ["shutdown.exe", "/s", "/t", "1"]
    else:
        # A Linux guest powers off without writing back its dirty pages: files written
        # seconds earlier came back empty. Its disk is flushed first.
        code, _, stderr, timed_out = await client.exec(["sync"], timeout_sec=300)
        if code != 0 or timed_out:
            raise ProviderStartError(f"could not flush {name}: {stderr}")
        command = ["systemctl", "poweroff", "--no-block"]
    code, _, stderr, timed_out = await client.exec(command, timeout_sec=30)
    if code != 0 or timed_out:
        raise ProviderStartError(f"could not shut down {name}: {stderr}")


#: Which of the paths it is given are directories in a Windows guest, with no reparse point
#: on their way.
_WINDOWS_DIRECTORIES = (
    "import json,os,stat,sys\n"
    "def plain(path):\n"
    "    parts = []\n"
    "    for part in path.rstrip('\\\\').split('\\\\'):\n"
    "        parts.append(part)\n"
    "        if len(parts) > 1 and os.lstat('\\\\'.join(parts)).st_file_attributes & "
    "stat.FILE_ATTRIBUTE_REPARSE_POINT:\n"
    "            return False\n"
    "    return True\n"
    "print(json.dumps([p for p in sys.argv[1:] if os.path.isdir(p) and plain(p)]))\n"
)
#: In a Windows verifier: bring online the copy of the snapshot's disk attached as
#: ``VIEW_DISK_NAME``, which it shows as its serial, mount its largest partition, the
#: solver's system drive, out of the way, and make each viewed path a junction to that path
#: on it, in place of the verifier's own. A disk whose serial is not its name, as a cloud's
#: NVMe disk may be, is found as the one disk that is neither the boot disk nor the system's.
_WINDOWS_VIEWS = rf"""
$ErrorActionPreference = 'Stop'
$disk = $null
for ($i = 0; $i -lt 60 -and -not $disk; $i++) {{
    $disk = Get-Disk | Where-Object {{ "$($_.SerialNumber)".Trim() -eq '{VIEW_DISK_NAME}' }}
    if (-not $disk -and $i -ge 20) {{
        $others = @(Get-Disk | Where-Object {{ -not $_.IsBoot -and -not $_.IsSystem }})
        if ($others.Count -eq 1) {{ $disk = $others[0] }}
    }}
    if (-not $disk) {{ Start-Sleep -Seconds 1 }}
}}
if (-not $disk) {{ throw 'no disk with the serial {VIEW_DISK_NAME} appeared' }}
# Its signature is the one of the disk the verifier booted from, when both come from one
# image: Windows keeps such a disk offline, and gives it another signature as it comes online.
if ($disk.IsOffline) {{ Set-Disk -Number $disk.Number -IsOffline $false }}
if ($disk.IsReadOnly) {{ Set-Disk -Number $disk.Number -IsReadOnly $false }}
$partition = Get-Partition -DiskNumber $disk.Number | Sort-Object Size -Descending |
    Select-Object -First 1
$root = 'C:\ProgramData\Orbit\viewed'
New-Item -ItemType Directory -Force -Path $root | Out-Null
$partition | Add-PartitionAccessPath -AccessPath "$root\"
foreach ($path in $paths) {{
    $source = Join-Path $root $path.Substring([IO.Path]::GetPathRoot($path).Length)
    if (Test-Path -LiteralPath $path) {{ Remove-Item -LiteralPath $path -Recurse -Force }}
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $path) | Out-Null
    New-Item -ItemType Junction -Path $path -Target $source | Out-Null
}}
"""


async def mounted_volumes(
    client: GuestClient, operating_system: OperatingSystem, volumes: Sequence[str]
) -> tuple[str, ...]:
    """Which of ``volumes``, the candidates the Provider handed the guest as it booted, are
    volumes of their own: those a Linux guest mounted as it booted, as its volume service
    records in ``/run/orbit/volumes.json``, or those that are directories in a Windows guest,
    which keeps them on its disk."""
    if not volumes:
        return ()
    if operating_system is OperatingSystem.LINUX:
        code, out, err, _ = await client.exec(["cat", "/run/orbit/volumes.json"])
        if code:
            raise ProviderStartError(f"the guest mounted no volumes: {err.strip()}")
        return tuple(json.loads(out))
    code, out, err, _ = await client.exec(
        [guestd.PYTHON["windows"], "-I", "-c", _WINDOWS_DIRECTORIES, *volumes]
    )
    if code:
        raise ProviderStartError(f"could not find the guest's volumes: {err.strip()}")
    return tuple(json.loads(out.splitlines()[-1]))


async def mount_views(
    client: GuestClient, operating_system: OperatingSystem, paths: Sequence[str]
) -> tuple[str, ...]:
    """Mount views of a snapshot's volumes at ``paths`` from the copy of its disk the
    Provider attached as ``VIEW_DISK_NAME``: a Linux guest mounts it read-only and overlays
    each volume's layer and directory under a layer of its own (``guest_volumes.py``); a
    Windows guest brings it online and makes each path a junction into it. Returns the paths
    it mounted."""
    if operating_system is OperatingSystem.LINUX:
        argv = [guestd.PYTHON["linux"], "-I", "/opt/orbit/volumes.py", "views"]
        code, out, err, _ = await client.exec([*argv, VIEW_DISK_NAME, json.dumps(list(paths))])
        if code:
            raise ProviderStartError(f"could not mount views of the snapshot: {err}")
        return tuple(json.loads(out.splitlines()[-1]))
    quoted = json.dumps(list(paths)).replace("'", "''")
    script = f"$paths = ConvertFrom-Json '{quoted}'\n{_WINDOWS_VIEWS}"
    code, _, err, _ = await client.exec(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
    )
    if code:
        raise ProviderStartError(f"could not mount views of the snapshot: {err.strip()}")
    return tuple(paths)
