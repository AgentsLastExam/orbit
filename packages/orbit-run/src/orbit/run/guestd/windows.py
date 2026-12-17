"""Launch an agent command with the interactive account's limited Windows token.

Executed by the elevated guest service as an isolated Python child. Keeping the launcher
alive lets guestd stream output and terminate the entire command tree on timeout. Only
the command, cwd and environment cross stdin, as its first line; the service's token is
never serialized.

A guestd that serves the agent as another account (``account``), as SYSTEM serves a Lane of
a machine of several desktops, gives the command the account's own environment under the
request's, and starts it with ``CreateProcessAsUserW``, which keeps it in guestd's job;
``CreateProcessWithTokenW`` would start it from the Secondary Logon service, outside the job,
and leave that service running. With ``stdin`` the command reads the rest of this one's
input, as Cua Driver's client does.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
from ctypes import wintypes as w
from typing import Any


class StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", w.DWORD),
        ("reserved", w.LPWSTR),
        ("desktop", w.LPWSTR),
        ("title", w.LPWSTR),
        ("x", w.DWORD),
        ("y", w.DWORD),
        ("x_size", w.DWORD),
        ("y_size", w.DWORD),
        ("x_chars", w.DWORD),
        ("y_chars", w.DWORD),
        ("fill", w.DWORD),
        ("flags", w.DWORD),
        ("show", w.WORD),
        ("reserved_size", w.WORD),
        ("reserved_bytes", w.LPBYTE),
        ("stdin", w.HANDLE),
        ("stdout", w.HANDLE),
        ("stderr", w.HANDLE),
    ]


class ProcessInfo(ctypes.Structure):
    _fields_ = [
        ("process", w.HANDLE),
        ("thread", w.HANDLE),
        ("pid", w.DWORD),
        ("tid", w.DWORD),
    ]


def main() -> int:
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    desktop = ctypes.WinDLL("user32", use_last_error=True)
    desktop.GetShellWindow.restype = w.HWND
    desktop.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    kernel.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    security.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    security.GetTokenInformation.argtypes = [
        w.HANDLE,
        ctypes.c_int,
        w.LPVOID,
        w.DWORD,
        ctypes.POINTER(w.DWORD),
    ]
    security.DuplicateTokenEx.argtypes = [
        w.HANDLE,
        w.DWORD,
        w.LPVOID,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.POINTER(w.HANDLE),
    ]
    security.CreateProcessWithTokenW.argtypes = [
        w.HANDLE,
        w.DWORD,
        w.LPCWSTR,
        w.LPWSTR,
        w.DWORD,
        w.LPVOID,
        w.LPCWSTR,
        ctypes.POINTER(StartupInfo),
        ctypes.POINTER(ProcessInfo),
    ]

    def check(ok: int) -> None:
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    request = _request(sys.stdin.fileno())
    account = bool(request.get("account"))
    token, primary = w.HANDLE(), w.HANDLE()
    shell_process = None
    process = ProcessInfo()
    size = w.DWORD()
    try:
        shell_pid = w.DWORD()
        check(desktop.GetWindowThreadProcessId(desktop.GetShellWindow(), ctypes.byref(shell_pid)))
        shell_process = kernel.OpenProcess(0x1000, False, shell_pid)
        check(shell_process)
        check(security.OpenProcessToken(shell_process, 0x000A, ctypes.byref(token)))
        elevated = w.DWORD()
        check(
            security.GetTokenInformation(
                token,
                20,
                ctypes.byref(elevated),
                ctypes.sizeof(elevated),
                ctypes.byref(size),
            )
        )
        if elevated.value:
            raise PermissionError("the desktop agent token is elevated; enable UAC in the image")
        # Ask for the rights permitted by the desktop token's DACL (MAXIMUM_ALLOWED).
        check(security.DuplicateTokenEx(token, 0x02000000, None, 2, 1, ctypes.byref(primary)))

        env = request["env"]
        argv = list(request.get("argv") or ())
        if account:
            env = _merged(_environment(primary), env)
            if argv and not os.path.dirname(argv[0]):
                argv[0] = shutil.which(argv[0], path=_variable(env, "PATH")) or argv[0]
        if request.get("shell"):
            shell = os.path.join(os.environ["SYSTEMROOT"], "System32", "cmd.exe")
            command = f'{subprocess.list2cmdline([shell])} /d /s /c "{request["shell"]}"'
        else:
            command = subprocess.list2cmdline(argv)
        environment = ctypes.create_unicode_buffer(
            "\0".join(f"{key}={value}" for key, value in sorted(env.items())) + "\0"
        )
        startup = StartupInfo()
        startup.cb = ctypes.sizeof(startup)
        startup.desktop = "winsta0\\default"
        startup.flags = 0x00000100  # STARTF_USESTDHANDLES
        if request.get("shell") or _console_program(argv[0], env):
            # It gets a console of its own, since this call cannot share guestd's; hidden, as
            # guestd's is, so nothing appears on the agent's desktop. A window program is
            # not hidden: the setting would apply to its first window.
            startup.flags |= 0x00000001  # STARTF_USESHOWWINDOW
            startup.show = 0  # SW_HIDE
        startup.stdout = msvcrt.get_osfhandle(sys.stdout.fileno())
        startup.stderr = msvcrt.get_osfhandle(sys.stderr.fileno())
        with open(os.devnull, "rb") as null:
            given = sys.stdin if request.get("stdin") else null
            startup.stdin = msvcrt.get_osfhandle(given.fileno())
            for handle in (startup.stdin, startup.stdout, startup.stderr):
                os.set_handle_inheritable(handle, True)
            if account:
                _enable(
                    security, kernel, "SeAssignPrimaryTokenPrivilege", "SeIncreaseQuotaPrivilege"
                )
                security.CreateProcessAsUserW.argtypes = [
                    w.HANDLE,
                    w.LPCWSTR,
                    w.LPWSTR,
                    w.LPVOID,
                    w.LPVOID,
                    w.BOOL,
                    w.DWORD,
                    w.LPVOID,
                    w.LPCWSTR,
                    ctypes.POINTER(StartupInfo),
                    ctypes.POINTER(ProcessInfo),
                ]
                # A console of its own, as CreateProcessWithTokenW would give it: guestd's is
                # SYSTEM's, whose buffer the account may not read.
                check(
                    security.CreateProcessAsUserW(
                        primary,
                        None,
                        ctypes.create_unicode_buffer(command),
                        None,
                        None,
                        True,
                        0x00000400 | 0x00000200 | 0x00000010,  # and CREATE_NEW_CONSOLE
                        environment,
                        request.get("cwd"),
                        ctypes.byref(startup),
                        ctypes.byref(process),
                    )
                )
            else:
                check(
                    security.CreateProcessWithTokenW(
                        primary,
                        0,
                        None,
                        ctypes.create_unicode_buffer(command),
                        0x00000400 | 0x00000200,  # Unicode environment, new process group.
                        environment,
                        request.get("cwd"),
                        ctypes.byref(startup),
                        ctypes.byref(process),
                    )
                )
        if kernel.WaitForSingleObject(process.process, 0xFFFFFFFF) == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        code = w.DWORD()
        check(kernel.GetExitCodeProcess(process.process, ctypes.byref(code)))
        return code.value
    finally:
        for handle in (process.thread, process.process, primary, token, shell_process):
            if handle:
                kernel.CloseHandle(handle)


def _request(stdin: int) -> dict[str, Any]:
    """The first line of ``stdin``, read a byte at a time so that the command inherits the
    rest unread."""
    line = bytearray()
    while not line.endswith(b"\n") and (byte := os.read(stdin, 1)):
        line += byte
    request: dict[str, Any] = json.loads(line)
    return request


def _environment(token: Any) -> dict[str, str]:
    """The environment Windows gives the account of ``token`` as it signs in."""
    profiles = ctypes.WinDLL("userenv", use_last_error=True)
    profiles.CreateEnvironmentBlock.argtypes = [ctypes.POINTER(w.LPVOID), w.HANDLE, w.BOOL]
    profiles.DestroyEnvironmentBlock.argtypes = [w.LPVOID]
    block = w.LPVOID()
    if not profiles.CreateEnvironmentBlock(ctypes.byref(block), token, False):
        raise ctypes.WinError(ctypes.get_last_error())
    values: dict[str, str] = {}
    try:
        address = block.value or 0
        while entry := ctypes.wstring_at(address):
            key, _, value = entry.partition("=")
            if key:
                values[key] = value
            address += (len(entry) + 1) * 2
    finally:
        profiles.DestroyEnvironmentBlock(block)
    return values


def _merged(base: dict[str, str], variables: dict[str, str]) -> dict[str, str]:
    """``base`` under ``variables``, whose names Windows compares without case."""
    named = {name.casefold() for name in variables}
    return {
        **{name: value for name, value in base.items() if name.casefold() not in named},
        **variables,
    }


def _variable(env: dict[str, str], name: str) -> str | None:
    return next((value for key, value in env.items() if key.casefold() == name.casefold()), None)


def _enable(security: Any, kernel: Any, *names: str) -> None:
    """Enable privileges this process's token holds, as SYSTEM's does these."""

    class Privileges(ctypes.Structure):
        _pack_ = 4
        _fields_ = [("count", w.DWORD), ("luid", ctypes.c_longlong), ("attributes", w.DWORD)]

    kernel.GetCurrentProcess.restype = w.HANDLE
    security.LookupPrivilegeValueW.argtypes = [
        w.LPCWSTR,
        w.LPCWSTR,
        ctypes.POINTER(ctypes.c_longlong),
    ]
    security.AdjustTokenPrivileges.argtypes = [
        w.HANDLE,
        w.BOOL,
        w.LPVOID,
        w.DWORD,
        w.LPVOID,
        w.LPVOID,
    ]
    token = w.HANDLE()
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), 0x28, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        for name in names:
            luid = ctypes.c_longlong()
            if security.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
                wanted = Privileges(1, luid.value, 2)  # SE_PRIVILEGE_ENABLED
                security.AdjustTokenPrivileges(token, False, ctypes.byref(wanted), 0, None, None)
    finally:
        kernel.CloseHandle(token)


def _console_program(name: str, env: dict[str, str]) -> bool:
    """Whether ``name`` runs in a console; a script or an unknown program is taken to."""
    found = shutil.which(name, path=_variable(env, "PATH"))
    if not found or not found.lower().endswith(".exe"):
        return True
    try:
        with open(found, "rb") as program:
            program.seek(0x3C)
            header = int.from_bytes(program.read(4), "little")
            program.seek(header + 0x5C)  # PE optional header's Subsystem
            return int.from_bytes(program.read(2), "little") != 2  # 2: a window program
    except (OSError, ValueError):
        return True


if __name__ == "__main__":
    raise SystemExit(main())
