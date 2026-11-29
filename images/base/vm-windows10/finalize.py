"""Finish a prepared Windows base offline, before compact.sh rewrites it.

Run by compact.sh inside Orbit's VM builder, next to ``framework_windows.py``, whose disk
helpers it uses. These steps need Windows not to be running: Tamper Protection keeps
Defender's services on while it runs, it holds its page file open, and it cannot shrink C:
past the files it will not move.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

import framework_windows as disk

#: Defender, and the Security Center that would warn that it is off. A sandbox is
#: disposable and scanned by nothing that reads its verdicts; Defender only costs CPU.
SERVICES = (
    "WinDefend", "WdNisSvc", "WdNisDrv", "WdFilter", "WdBoot", "Sense",
    "SecurityHealthService", "wscsvc",
)  # fmt: skip
RUN = r"\Microsoft\Windows\CurrentVersion\Run"
#: Data a running Windows rebuilds or never reads back. The component store keeps what
#: servicing needs, so the last cumulative update's unpacked copy is not among it.
REMOVED = (
    "/ProgramData/Microsoft/Windows Defender/Definition Updates",
    "/ProgramData/Microsoft/Windows Defender/Platform",
    "/ProgramData/Microsoft/Windows Defender/Scans",
    "/pagefile.sys",
    "/swapfile.sys",
    "/hiberfil.sys",
    "/DumpStack.log",
    "/DumpStack.log.tmp",
)
#: The GPT type of a Windows recovery partition, which a cloud image keeps right after C:
#: and which would stop C: from ever growing.
RECOVERY = "DE94BBA4-06D1-4D40-A16A-BFD50179D6AC"
#: What C: keeps free once shrunk to what it holds: room for the page file and what Windows
#: writes as it starts. Orbit grows C: to each Sandbox's storage_mb.
ROOM = 4 << 30
MIB = 1 << 20
DONE = "orbit-done"


def main(image: Path) -> int:
    try:
        with tempfile.TemporaryDirectory(prefix="orbit-hives-") as temporary:
            hives = Path(temporary)
            for hive in ("SYSTEM", "SOFTWARE"):
                disk.guestfish(
                    image, f"download {disk.CONFIG}/{hive} {hives}/{hive}", readonly=True
                )
            control = disk.control_set(hives)
            present = [
                name
                for name in SERVICES
                if "[" in disk.export(hives, "SYSTEM", f"\\{control}\\Services\\{name}")
            ]
            disk.merge(
                hives / "SYSTEM",
                _registry(
                    f'[HKEY_LOCAL_MACHINE\\SYSTEM\\{control}\\Services\\{name}]\r\n"Start"=dword:00000004'
                    for name in present
                ),
            )
            if "SecurityHealth" in disk.values(disk.export(hives, "SOFTWARE", RUN), RUN):
                disk.merge(
                    hives / "SOFTWARE",
                    _registry([f'[HKEY_LOCAL_MACHINE\\SOFTWARE{RUN}]\r\n"SecurityHealth"=-']),
                )
            removals = "\n".join(f'rm-rf "{path}"' for path in REMOVED)
            disk.guestfish(
                image,
                f"""
                {removals}
                glob rm-rf /Windows/servicing/LCU/*
                upload {hives}/SYSTEM {disk.CONFIG}/SYSTEM
                upload {hives}/SOFTWARE {disk.CONFIG}/SOFTWARE
                """,
            )
            print(f"disabled: {', '.join(present)}", flush=True)
        _fit(image)
        disk.guestfish(image, "zero-free-space /")
    except disk.Lacks as reason:
        print(f"Orbit: {reason}", file=sys.stderr)
        return 1
    return 0


def _fit(image: Path) -> None:
    """Delete the recovery partitions after C:, shrink C: to what it holds and ``ROOM``, and
    the disk to end right after it, with the GPT's backup at its new end."""
    root = _fish(image, "inspect-os").strip()
    match = re.fullmatch(r"(/dev/sd[a-z])(\d+)", root)
    if match is None:
        raise disk.Lacks(f"the Windows root filesystem is on {root!r}, not on a partition")
    device, number = match[1], int(match[2])
    partitions = _partitions(image, device)
    start = partitions[number]["part_start"]
    after = sorted(
        (n for n, part in partitions.items() if part["part_start"] > start), reverse=True
    )
    if after:
        kinds = _fish(image, "\n".join(f"part-get-gpt-type {device} {n}" for n in after)).split()
        foreign = [n for n, kind in zip(after, kinds, strict=True) if kind.upper() != RECOVERY]
        if foreign:
            raise disk.Lacks(f"partitions {foreign} that are not for recovery follow C:")
    minimum = int(_fish(image, f"vfs-minimum-size {root}").strip())
    size = -(-(minimum + ROOM) // MIB) * MIB
    if size >= partitions[number]["part_size"]:
        raise disk.Lacks(f"C: holds {minimum // MIB} MiB and has less than {ROOM // MIB} MiB free")
    # The disk ends a MiB after C:, where the GPT's backup goes.
    end = start + size + MIB
    commands = [
        *(f"part-del {device} {n}" for n in after),
        f"ntfsresize {root} size:{size}",
        # ntfsresize marks the volume for a check at the next boot, which every Sandbox
        # would then run; the resize left nothing for it to find. parted asks before it
        # shrinks a partition; sfdisk keeps its start, type and GUID, which the boot
        # configuration names it by.
        f'debug sh "ntfsfix --clear-dirty {root} && echo ,{size // 512} | '
        f'sfdisk --no-reread --no-tell-kernel -N {number} {device} && echo {DONE}"',
    ]
    if DONE not in _fish(image, "\n".join(commands)):
        raise disk.Lacks(f"could not shrink C: to {size // MIB} MiB")
    done = subprocess.run(
        ["qemu-img", "resize", "--shrink", "-f", "qcow2", str(image), str(end)],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    if done.returncode != 0:
        raise disk.Lacks(f"could not shrink the disk: {done.stderr.strip()}")
    _fish(image, f"part-expand-gpt {device}")
    print(f"C: is {size // MIB} MiB, {minimum // MIB} MiB of it held; the disk {end // MIB} MiB")


def _partitions(image: Path, device: str) -> dict[int, dict[str, int]]:
    """The disk's partitions by number, with their start, end and size in bytes."""
    found: dict[int, dict[str, int]] = {}
    current: dict[str, int] = {}
    for line in _fish(image, f"part-list {device}").splitlines():
        if field := re.fullmatch(r"\s*(part_\w+): (\d+)", line):
            current[field[1]] = int(field[2])
            if field[1] == "part_size":
                found[current["part_num"]] = current
                current = {}
    return found


def _fish(image: Path, commands: str) -> str:
    """One appliance boot that runs ``commands`` on the disk, its filesystems unmounted."""
    done = subprocess.run(
        ["guestfish", "--format=qcow2", "-a", str(image)],
        input=f"run\n{commands}\n", capture_output=True, text=True, check=False,
    )  # fmt: skip
    if done.returncode != 0:
        raise disk.Lacks(f"could not edit the Windows disk: {(done.stderr or done.stdout)[-1500:]}")
    return done.stdout


def _registry(keys) -> str:  # type: ignore[no-untyped-def]
    return "\r\n\r\n".join(["Windows Registry Editor Version 5.00", *keys]) + "\r\n"


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1])))
