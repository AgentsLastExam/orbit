"""The station Provider on a real Windows machine: what the shared contract asks of a Sandbox,
as Windows commands, and what only a Station promises: Lanes at once where the edition allows,
each its own account, desktop and Cua Driver, and the rest queued; Git for the agent wherever
the machine has none; admission by the memory the machine's own programs use; a Lane held to
its memory, which the page file never adds to; a Lane that leaves nothing behind whatever its
agent planted; a kept Lane reached by a later Run; the framework a later Run joins; and the
machine left as it was once Orbit is uninstalled.

It runs against the machine ``ORBIT_TEST_STATION_HOST`` names, as the elevated administrator
``ORBIT_TEST_STATION_USER`` with the key ``ORBIT_TEST_STATION_KEY``, and is selected with
``-m needs_station``; on Linux or macOS, ``test_provider_station.py`` runs instead. Use a
disposable Windows Server with the Remote Desktop Session Host role, which opens three Lanes at
once, or a Windows 10 or 11 Pro, Enterprise or Education, which opens one, prepared as
``docs/guides/station.md`` says, with no Orbit framework on it: the suite compares the machine
before its first Lane and after Orbit is uninstalled. Docker on the Host runs each Lane's
Remote Desktop client.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections.abc import AsyncIterator
from pathlib import PureWindowsPath

import pytest
from tests.station_snapshot import WINDOWS_WALKER, differences, windows_snapshot

from orbit.core.config import StationProviderConfig
from orbit.core.errors import ProviderCapabilityError
from orbit.core.sandbox import Identity, ImageRef, Sandbox, SandboxRequest, SandboxRole
from orbit.core.taskspec import ImageKind, NetworkMode, NetworkPolicy, OperatingSystem, Resources
from orbit.run.providers.station import StationProvider
from orbit.run.providers.station.stationctl import REMOTE_DESKTOP_RULES
from orbit.run.providers.station.windows import ROOT

HOST = os.environ.get("ORBIT_TEST_STATION_HOST", "")

pytestmark = [
    pytest.mark.conformance,
    pytest.mark.needs_station,
    pytest.mark.skipif(not HOST, reason="ORBIT_TEST_STATION_HOST is not set"),
]

PROVIDER = StationProvider(
    StationProviderConfig(
        host=HOST or "unset.invalid",
        user=os.environ.get("ORBIT_TEST_STATION_USER", "Administrator"),
        identity_file=os.environ.get("ORBIT_TEST_STATION_KEY") or None,
        port=int(os.environ.get("ORBIT_TEST_STATION_PORT", "22")),
        # Another system's administrator may need it to answer the probe this suite skips by.
        sudo_password_file=os.environ.get("ORBIT_TEST_STATION_SUDO_PASSWORD_FILE") or None,
        lanes=3,
    )
)
#: The machine before the suite's first Lane, taken once, before its framework exists.
_BEFORE: dict[str, list[str]] = {}


@pytest.fixture(scope="module", autouse=True)
def windows_machine_before() -> None:
    if not HOST:
        return
    if asyncio.run(PROVIDER.facts()).os is not OperatingSystem.WINDOWS:
        pytest.skip("the machine does not run Windows: test_provider_station.py serves it")
    if not _BEFORE:
        _BEFORE.update(asyncio.run(windows_snapshot(PROVIDER.machine)))


async def _request(**overrides: object) -> SandboxRequest:
    image = await PROVIDER.prepare_image(ImageRef(kind=ImageKind.VM, reference="windows"))
    base: dict[str, object] = {
        "episode_id": "conformance",
        "os": OperatingSystem.WINDOWS,
        "prepared_image": image,
        "resources": Resources(cpus=1, memory_mb=2048),
        "network": NetworkPolicy(mode=NetworkMode.OPEN),
    }
    return SandboxRequest(**(base | overrides))  # type: ignore[arg-type]


async def _powershell(sandbox: Sandbox, script: str, identity: Identity) -> str:
    result = await sandbox.exec(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        identity=identity,
        timeout_sec=180,
    )
    assert result.exit_code == 0, (result.stdout + result.stderr)[-2000:]
    return result.stdout


class TestWindowsStation:
    async def test_it_serves_open_windows_solvers_and_refuses_what_a_lane_cannot_be(self) -> None:
        await PROVIDER.preflight()
        profiles = await PROVIDER.profiles()
        assert {profile.os for profile in profiles} == {OperatingSystem.WINDOWS}
        for profile in profiles:
            assert profile.gui and profile.network_modes == {NetworkMode.OPEN}
        with pytest.raises(ProviderCapabilityError):
            await PROVIDER.create(await _request(role=SandboxRole.VERIFIER))
        with pytest.raises(ProviderCapabilityError):
            await PROVIDER.create(await _request(network=NetworkPolicy(mode=NetworkMode.BLOCK)))

    async def test_commands_files_and_the_two_identities(self) -> None:
        """The agent is the Lane's own standard account in its own environment; the framework
        is SYSTEM, whose files and stages the agent cannot read; exit codes and both streams
        arrive; a file written comes back as it was."""
        async with await PROVIDER.create(await _request(env={"TASK_VARIABLE": "given"})) as sandbox:
            assert re.fullmatch(r"orbit_[0-9a-f]{8}", sandbox.agent_user)
            assert PureWindowsPath(sandbox.stage_root).parent.name == sandbox.lane.id  # type: ignore[attr-defined]
            result = await sandbox.exec(
                ["cmd.exe", "/d", "/c", "echo out& echo err 1>&2& exit /b 3"],
                identity=Identity.AGENT,
            )
            assert (result.exit_code, result.stdout.strip(), result.stderr.strip()) == (
                3,
                "out",
                "err",
            )
            agent = await _powershell(
                sandbox,
                "[Security.Principal.WindowsIdentity]::GetCurrent().Name; $env:USERPROFILE; "
                "$env:TASK_VARIABLE",
                Identity.AGENT,
            )
            account, home, variable = agent.split()
            assert account.casefold().endswith("\\" + sandbox.agent_user.casefold())
            assert (home, variable) == (sandbox.agent_home, "given")
            framework = await _powershell(
                sandbox, "[Security.Principal.WindowsIdentity]::GetCurrent().User.Value",
                Identity.FRAMEWORK,
            )  # fmt: skip
            assert framework.strip() == "S-1-5-18"
            probe = (
                "$reached = @()\n"
                f"foreach ($path in '{ROOT}\\state', '{ROOT}\\guestd\\main.py', "
                f"'{sandbox.stage_root}', '{ROOT}\\lanes') {{\n"
                "  try { [void](Get-ChildItem -LiteralPath $path -ErrorAction Stop); "
                '$reached += "read $path" } catch { }\n}\n'
                "try { 'x' | Set-Content C:\\Windows\\orbit-conformance.txt -ErrorAction Stop; "
                "$reached += 'wrote C:\\Windows' } catch { }\n"
                "if (([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]"
                "::GetCurrent()).IsInRole('Administrators')) { $reached += 'administrator' }\n"
                "$reached"
            )
            assert (await _powershell(sandbox, probe, Identity.AGENT)).split() == []
            path = f"{sandbox.agent_home}\\conformance.bin"
            data = bytes(range(256)) * 1000
            await sandbox.write_file(path, data, identity=Identity.AGENT)
            assert await sandbox.read_file(path) == data

    async def test_lanes_at_once_each_type_into_their_own_desktop(self) -> None:
        """Three Lanes at once: each its own account and desktop, typed into through its own
        Cua Driver, and none reaches another's profile, Driver or guestd."""
        if PROVIDER.lanes < 3:
            pytest.skip(f"the machine's edition signs {PROVIDER.lanes} accounts in at once")
        requests = [await _request() for _ in range(3)]
        sandboxes = list(await asyncio.gather(*(PROVIDER.create(each) for each in requests)))
        try:
            assert len({sandbox.agent_user for sandbox in sandboxes}) == 3
            typed = await asyncio.gather(*(_type_into_notepad(each) for each in sandboxes))
            assert typed == [f"typed in {each.agent_user}" for each in sandboxes]
            for me in sandboxes:
                for other in sandboxes:
                    if other is not me:
                        assert await _crossed(me, other) == []
        finally:
            await asyncio.gather(*(each.destroy() for each in sandboxes))

    async def test_a_lane_is_held_to_its_memory_and_a_process_past_it_fails_alone(self) -> None:
        """The Lane's job limits what its processes commit, so memory a process holds counts
        when its pages are in the page file too: the page file never adds to a Lane's
        memory."""
        async with await PROVIDER.create(await _request()) as sandbox:
            paging = await _powershell(
                sandbox,
                "(Get-CimInstance Win32_PageFileUsage | Measure-Object AllocatedBaseSize -Sum).Sum",
                Identity.FRAMEWORK,
            )
            script = (
                "import ctypes, sys\n"
                "kernel = ctypes.WinDLL('kernel32')\n"
                "kernel.GetCurrentProcess.restype = ctypes.c_void_p\n"
                "kernel.SetProcessWorkingSetSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t, "
                "ctypes.c_size_t]\n"
                "held = bytearray(b'1') * (1536 << 20)\n"
                "# Out to the page file, where the machine has one: still the Lane's.\n"
                "kernel.SetProcessWorkingSetSize(kernel.GetCurrentProcess(), -1, -1)\n"
                "try:\n    more = bytearray(b'1') * (1536 << 20)\nexcept MemoryError:\n"
                "    print('refused'); sys.exit(0)\nprint('allocated')\n"
            )
            result = await sandbox.exec(
                [r"C:\ProgramData\Orbit\python\python.exe", "-c", script],
                identity=Identity.AGENT,
                timeout_sec=300,
            )
            assert result.stdout.strip() == "refused", (paging, result)
            assert (await sandbox.exec(["cmd.exe", "/c", "echo alive"])).stdout.strip() == "alive"

    async def test_the_agent_has_git_and_remote_desktop_is_reached_through_ssh_alone(self) -> None:
        """Git for Windows on the agent's search path and its Git Bash, which CLIs launch
        through, both the framework's; Remote Desktop on, and where Orbit turned it on, its
        port blocked from the network."""
        async with await PROVIDER.create(await _request()) as sandbox:
            assert sandbox.git_bash.startswith(PureWindowsPath(PROVIDER.backend.home).as_posix())
            bash = await sandbox.exec(
                [sandbox.git_bash, "-c", 'export PATH="/usr/bin:$PATH"; uname -m; git --version'],
                identity=Identity.AGENT,
            )
            assert bash.ok and bash.stdout.split()[0] == "x86_64", bash
            plain = await sandbox.exec(
                ["cmd.exe", "/d", "/c", "git --version"],
                cwd=sandbox.agent_home,
                identity=Identity.AGENT,
            )
            assert plain.stdout.startswith("git version"), plain
        state = await _admin_powershell(
            r"""$s = Get-Content -Raw C:\ProgramData\Orbit\state\windows.json | ConvertFrom-Json
"deny=$($s.remote_desktop.deny)"
$server = Get-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server'
"now=$($server.fDenyTSConnections)"
Get-NetFirewallRule -DisplayName 'OrbitStation-*' -ErrorAction SilentlyContinue |
  ForEach-Object { "rule=$($_.DisplayName) $($_.Enabled) $($_.Action)" }
"""
        )
        found = dict(line.split("=", 1) for line in state.splitlines() if "=" in line)
        assert found["now"] == "0", state
        if found["deny"] not in ("", "0"):
            for rule in REMOTE_DESKTOP_RULES:
                assert f"rule={rule} True Block" in state, state

    async def test_a_lane_leaves_nothing_whatever_its_agent_planted(self) -> None:
        """Files where every account writes, a scheduled task of its own, a stored credential,
        a program started from its desktop and one detached from every command, an SSH key
        it trusts: once the Lane is destroyed, its account, profile, processes, tasks, files
        and every registry entry naming its SID are gone."""
        sandbox = await PROVIDER.create(await _request())
        name, sid = sandbox.agent_user, sandbox.lane.sid  # type: ignore[attr-defined]
        try:
            planted = await _powershell(sandbox, _PLANT, Identity.AGENT)
            assert "planted" in planted, planted
        finally:
            await sandbox.destroy()
        left = await PROVIDER.backend.powershell(  # type: ignore[attr-defined]
            PROVIDER.machine, _LEFT, "-Account", name, "-Sid", sid, timeout_sec=900
        )
        assert left[0] == 0 and left[1].strip() == "", left

    async def test_a_kept_lane_is_listed_reattached_by_a_later_gateway_and_destroyed(
        self,
    ) -> None:
        async with _gateway(b"first") as first, _gateway(b"later") as later:
            request = await _request(retention="keep", gateway_url=f"http://127.0.0.1:{first}")
            sandbox = await PROVIDER.create(request)
            retained = await sandbox.retain(roles=("solver",), reason="conformance")
            try:
                listed = {each["handle"] for each in await PROVIDER.list_retained()}
                assert retained.handle in listed
                attached = await PROVIDER.attach_retained(
                    retained.handle,
                    request.model_copy(update={"gateway_url": f"http://127.0.0.1:{later}"}),
                    sandbox.allocation,
                    sandbox.resolved_image,
                )
                assert attached.gateway_url == sandbox.gateway_url
                reached = await _powershell(
                    attached,
                    f"(Invoke-WebRequest -UseBasicParsing '{attached.gateway_url}').Content",
                    Identity.AGENT,
                )
                assert reached.strip() == "later"
                await attached.retain(roles=("solver",), reason="conformance")
            finally:
                await PROVIDER.destroy_retained(retained.handle)
            listed = {each["handle"] for each in await PROVIDER.list_retained()}
            assert retained.handle not in listed


class TestWindowsQueueAndMemory:
    """What a Station promises of its room: requests beyond its Lanes, as many as the edition
    signs in at once, wait their turn, first come first served; memory the machine's own
    programs use holds fewer Lanes, yet one always opens."""

    async def test_an_edition_allows_its_sessions_and_the_rest_wait_their_turn(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        facts = await PROVIDER.facts()
        assert PROVIDER.lanes == (1 if "Windows 1" in facts.details else 3), facts.details
        small = Resources(cpus=1, memory_mb=1024)
        requests = [await _request(resources=small) for _ in range(PROVIDER.lanes)]
        opened = list(await asyncio.gather(*(PROVIDER.create(each) for each in requests)))
        first = second = None
        try:
            with caplog.at_level(logging.INFO, logger="orbit.execution"):
                first = asyncio.create_task(PROVIDER.create(await _request(resources=small)))
                await asyncio.sleep(10)
                second = asyncio.create_task(PROVIDER.create(await _request(resources=small)))
                await asyncio.sleep(20)
                assert not first.done() and not second.done()
                waits = [each.getMessage() for each in caplog.records]
                assert any("the most Lanes it runs at once" in each for each in waits), waits
                assert any("1 earlier request" in each for each in waits), waits
                await opened.pop().destroy()
                opened.append(await asyncio.wait_for(first, 600))
                await asyncio.sleep(10)
                assert not second.done()
                await opened.pop(0).destroy()
                opened.append(await asyncio.wait_for(second, 600))
        finally:
            for task in (first, second):
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task
                elif task is not None and task.exception() is None and task.result() not in opened:
                    opened.append(task.result())
            await asyncio.gather(*(each.destroy() for each in opened))

    async def test_memory_the_machines_own_programs_use_holds_fewer_lanes(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A program outside the Lanes takes all the free memory but room for one Lane, which
        still opens; where the edition signs in more than one account, the next Lane waits
        until the program ends."""
        machine = PROVIDER.machine
        python = rf"{PROVIDER.backend.home}\python\python.exe"
        _, free, _ = await machine.run(
            "powershell -NoProfile -Command "
            "(Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory"
        )
        cost = PROVIDER.backend.desktop_cost(await PROVIDER.facts())
        hog = int(free.strip()) // 1024 - (1024 + 2 * cost)
        program = (
            f"import time; held = bytearray(b'1') * ({hog} << 20); "
            "print('held', flush=True); time.sleep(3600)"
        )
        holder = await machine.session(f'{python} -I -c "{program}"')
        sandboxes: list[Sandbox] = []
        waiting = None
        try:
            assert holder.stdout is not None
            line = await asyncio.wait_for(holder.stdout.readline(), 600)
            assert line.strip() == b"held", line
            small = Resources(cpus=1, memory_mb=1024)
            sandboxes.append(await PROVIDER.create(await _request(resources=small)))
            if PROVIDER.lanes > 1:
                with caplog.at_level(logging.INFO, logger="orbit.execution"):
                    waiting = asyncio.create_task(PROVIDER.create(await _request(resources=small)))
                    await asyncio.sleep(30)
                    assert not waiting.done()
                    said = [each.getMessage() for each in caplog.records]
                    assert any("its own programs use" in each for each in said), said
                holder.kill()
                await holder.wait()
                sandboxes.append(await asyncio.wait_for(waiting, 600))
        finally:
            if holder.returncode is None:
                holder.kill()
                await holder.wait()
            if waiting is not None and not waiting.done():
                waiting.cancel()
                with contextlib.suppress(BaseException):
                    await waiting
            await asyncio.gather(*(each.destroy() for each in sandboxes))


async def _admin_powershell(script: str) -> str:
    code, stdout, stderr = await PROVIDER.backend.powershell(  # type: ignore[attr-defined]
        PROVIDER.machine, script, timeout_sec=300
    )
    assert code == 0, (stdout + stderr)[-2000:]
    return stdout


async def _type_into_notepad(sandbox: Sandbox) -> str:
    note = f"{sandbox.agent_home}\\note.txt"
    await _powershell(
        sandbox,
        f"Set-Content -LiteralPath '{note}' -Value $null; "
        f"Start-Process notepad.exe -ArgumentList '\"{note}\"' -WindowStyle Maximized",
        Identity.AGENT,
    )
    for _ in range(60):
        shown = await _powershell(
            sandbox,
            "(Get-Process notepad -ErrorAction SilentlyContinue | "
            "Where-Object MainWindowTitle).MainWindowTitle",
            Identity.AGENT,
        )
        if "note" in shown:
            break
        await asyncio.sleep(0.5)
    await asyncio.sleep(1.5)
    await sandbox.inject_input(
        [
            {"type": "click", "coordinate": [500, 500]},
            {"type": "type", "text": f"typed in {sandbox.agent_user}"},
            {"type": "key", "keys": ["ctrl", "s"]},
            {"type": "wait", "duration_ms": 1500},
        ]
    )
    return (await sandbox.read_file(note)).decode("utf-8-sig").strip()


async def _crossed(me: Sandbox, other: Sandbox) -> list[str]:
    """What of ``other`` the agent of ``me`` reaches: its profile, its Cua Driver's pipe, or
    its guestd without the token."""
    lane = other.lane  # type: ignore[attr-defined]
    probe = (
        "$reached = @()\n"
        f"try {{ [void](Get-ChildItem -LiteralPath '{other.agent_home}' -ErrorAction Stop); "
        "$reached += 'profile' } catch { }\n"
        "try { $pipe = [IO.Pipes.NamedPipeClientStream]::new('.', "
        f"'orbit-cua-driver-{other.agent_user}', 'InOut'); $pipe.Connect(3000); "
        "$pipe.Dispose(); $reached += 'driver' } catch { }\n"
        f"try {{ $client = [Net.Sockets.TcpClient]::new('{lane.address}', {lane.port}); "
        "$stream = $client.GetStream(); $hello = [Text.Encoding]::UTF8.GetBytes("
        '\'{"id":1,"op":"health","params":{}}\' + "`n"); $stream.Write($hello, 0, '
        "$hello.Length); $reader = [IO.StreamReader]::new($stream); $answer = "
        "$reader.ReadLine(); if ($answer -match '\"ok\": ?true') { $reached += 'guestd' }; "
        "$client.Close() } catch { }\n"
        "$reached"
    )
    return (await _powershell(me, probe, Identity.AGENT)).split()


@contextlib.asynccontextmanager
async def _gateway(name: bytes) -> AsyncIterator[int]:
    """A stand-in Gateway on the Host that answers with its ``name``."""

    async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(Exception):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n"
                b"Connection: close\r\n\r\n%s" % (len(name), name)
            )
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    try:
        yield int(server.sockets[0].getsockname()[1])
    finally:
        server.close()
        await server.wait_closed()


#: As the Lane, by PowerShell: leftovers a real agent could leave.
_PLANT = r"""
$ErrorActionPreference = 'Continue'
$tag = [guid]::NewGuid().ToString('N').Substring(0, 8)
'left' | Set-Content "C:\Users\Public\leftover-$tag.txt"
New-Item -ItemType Directory "C:\Users\Public\leftdir-$tag\nested" -Force | Out-Null
'x' | Set-Content "C:\Users\Public\leftdir-$tag\nested\f.txt"
'left' | Set-Content "C:\ProgramData\leftover-$tag.txt"
New-Item -ItemType Directory "C:\leftover-$tag" -Force | Out-Null
'left' | Set-Content "$env:windir\Temp\leftover-$tag.txt" -ErrorAction SilentlyContinue
cmd.exe /c mklink /J "C:\Users\Public\link-$tag" C:\Windows | Out-Null
$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c exit'
$when = New-ScheduledTaskTrigger -Once -At (Get-Date).AddHours(2)
Register-ScheduledTask -TaskName "leftover-$tag" -Action $action -Trigger $when | Out-Null
cmdkey /generic:leftover-$tag /user:someone /pass:something | Out-Null
Start-Process notepad.exe
Start-Process powershell.exe -WindowStyle Hidden `
  -ArgumentList '-NoProfile', '-Command', 'Start-Sleep 7200'
New-Item -ItemType Directory "$env:USERPROFILE\.ssh" -Force | Out-Null
'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOrbitOrbitOrbitOrbitOrbitOrbitOrbitOrbit left' |
  Set-Content "$env:USERPROFILE\.ssh\authorized_keys"
$run = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
Set-ItemProperty $run -Name leftover -Value 'notepad.exe'
'planted'
"""

#: As the administrator, by PowerShell, after a Lane is gone: whatever of it is left.
_LEFT = (
    r"""param([string]$Account, [string]$Sid)
$ErrorActionPreference = 'Continue'
Remove-Item -LiteralPath $PSCommandPath -ErrorAction SilentlyContinue
function Owned($path) {
  try { (Get-Acl -LiteralPath $path -ErrorAction Stop).Owner -like "*$Account" } catch { $false }
}
"""
    + WINDOWS_WALKER
    + r"""
if (Get-LocalUser -Name $Account -ErrorAction SilentlyContinue) { 'ACCOUNT LEFT' }
if (Test-Path "C:\Users\$Account") { 'PROFILE LEFT' }
$key = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\' + $Sid
if (Test-Path $key) { 'PROFILE RECORD LEFT' }
Get-CimInstance Win32_Process | ForEach-Object {
  $owner = Invoke-CimMethod -InputObject $_ -MethodName GetOwnerSid -ErrorAction SilentlyContinue
  if ($owner.Sid -eq $Sid) { "PROCESS LEFT $($_.Name)" } }
Get-ScheduledTask | Where-Object {
  $_.Principal.UserId -eq $Account -or ([string]$_.Author).EndsWith($Account) } |
  ForEach-Object { "TASK LEFT $($_.TaskName)" }
Get-NetFirewallRule | Where-Object Owner -eq $Sid | ForEach-Object { "RULE LEFT $($_.Name)" }
foreach ($place in 'C:\Users\Public', 'C:\ProgramData', 'C:\Windows\Temp') {
  Get-ChildItem -LiteralPath $place -Recurse -Force -Attributes !ReparsePoint `
      -ErrorAction SilentlyContinue | Where-Object {
    Owned $_.FullName } |
    ForEach-Object { "FILE LEFT $($_.FullName)" }
}
Get-ChildItem -LiteralPath 'C:\' -Force | Where-Object {
  Owned $_.FullName } |
  ForEach-Object { "FILE LEFT $($_.FullName)" }
if (Test-Path "C:\`$Recycle.Bin\$Sid") { 'RECYCLE BIN LEFT' }
if (Test-Path "Registry::HKEY_USERS\$Sid") { 'HIVE LEFT' }
foreach ($hive in 'SOFTWARE', 'SYSTEM') {
  [OrbitSnapshot]::Naming($hive, $Sid) | ForEach-Object { "REGISTRY LEFT $_" }
}
"""
)


class TestTheWindowsMachineIsLeftAsItWas:
    """The framework stays once the suite's Run ends, a later Run joins it as it is, and once
    Orbit is uninstalled the machine is as it was before the suite's first Lane, in
    everything a Run or a Lane could leave, Remote Desktop's setting included."""

    async def test_a_later_run_joins_the_framework_installed(self) -> None:
        await PROVIDER.close()
        home = PROVIDER.backend.home
        made = rf"(Get-Item -LiteralPath '{home}\stationctl.py').CreationTimeUtc.Ticks"
        before = (await _admin_powershell(made)).strip()
        assert before, "the Run's end removed the framework"
        later = StationProvider(PROVIDER.config)
        try:
            await later.preflight()
            assert later.backend.home == home
            async with await later.create(await _request()):
                pass
        finally:
            await later.close()
        assert (await _admin_powershell(made)).strip() == before, "installed again"

    async def test_the_machine_is_as_it_was_before_the_run(self) -> None:
        await PROVIDER.close()
        await PROVIDER.uninstall()
        _, present, _ = await PROVIDER.machine.run(f"if exist {ROOT} echo present")
        assert present.strip() == "", "the framework is still installed"
        after = await windows_snapshot(PROVIDER.machine)
        assert _BEFORE, "no snapshot was taken before the suite"
        assert differences(_BEFORE, after) == "", json.dumps(differences(_BEFORE, after))
