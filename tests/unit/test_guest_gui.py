from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import pytest

from orbit.run.guestd import gui

pytestmark = pytest.mark.unit


def test_cua_driver_is_the_only_gui_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gui.sys, "platform", "linux")
    calls: list[tuple[str, dict[str, object]]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command[1] == "mcp"
        request = json.loads(str(kwargs["input"]).splitlines()[-1])["params"]
        tool, arguments = request["name"], request["arguments"]
        calls.append((tool, arguments))
        result: dict[str, object] = {"structuredContent": {"verified": True}}
        if tool == "get_screen_size":
            result = {"structuredContent": {"width": 200, "height": 100, "scale_factor": 1}}
        elif tool == "get_desktop_state":
            result = {"content": [{"type": "image", "data": base64.b64encode(b"png").decode()}]}
        reply = {"jsonrpc": "2.0", "id": 1, "result": result}
        return subprocess.CompletedProcess(command, 0, json.dumps(reply) + "\n", "")

    monkeypatch.setattr(gui.shutil, "which", lambda name: "/usr/bin/cua-driver")
    monkeypatch.setattr(gui.subprocess, "run", run)

    assert gui.capture_screen() == b"png"
    assert gui.capture_screen(640) == b"png"
    assert gui.dispatch_actions([{"type": "click", "coordinate": [500, 500]}]) == 1
    assert calls == [
        ("get_desktop_state", {}),
        ("get_desktop_state", {"max_image_dimension": 640}),
        ("get_screen_size", {}),
        ("click", {"x": 100, "y": 50, "scope": "desktop", "button": "left", "count": 1}),
    ]


def _program(path: Path, subsystem: int) -> Path:
    """A file with just the PE header fields the Windows launcher reads."""
    header = bytearray(0x200)
    header[0x3C:0x40] = (0x80).to_bytes(4, "little")
    header[0x80 + 0x5C : 0x80 + 0x5E] = subsystem.to_bytes(2, "little")
    path.write_bytes(bytes(header))
    path.chmod(0o755)
    return path


def test_only_console_programs_start_with_a_hidden_window(tmp_path: Path) -> None:
    from orbit.run.guestd import windows

    _program(tmp_path / "notepad.exe", 2)
    _program(tmp_path / "git.exe", 3)
    (tmp_path / "npm.cmd").write_text("@echo off\n")
    env = {"PATH": str(tmp_path)}
    assert not windows._console_program(str(tmp_path / "notepad.exe"), env)
    assert windows._console_program(str(tmp_path / "git.exe"), env)
    assert windows._console_program(str(tmp_path / "npm.cmd"), env)
    assert windows._console_program("missing.exe", env)


def test_root_calls_the_driver_as_the_account_that_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd

    socket = tmp_path / "driver.sock"
    socket.write_text("")
    agent = pwd.struct_passwd(("user", "x", 1000, 1000, "", "/home/user", "/bin/sh"))
    monkeypatch.setattr(gui.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gui.os, "stat", lambda path: type("Stat", (), {"st_uid": 1000})())
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: agent)
    options = gui._as_daemon_owner(str(socket))
    assert options["env"]["HOME"] == "/home/user" and callable(options["preexec_fn"])
    monkeypatch.setattr(gui.os, "geteuid", lambda: 1000)
    assert "preexec_fn" not in gui._as_daemon_owner(str(socket))  # already that account


def test_root_runs_no_driver_before_the_agents_daemon_and_no_driver_reports_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cua Driver run as root with the image's HOME, the agent's, left a root-owned
    ``~/.cua-driver`` there; and every Driver sends usage events unless told not to."""
    import io
    import pwd

    socket = tmp_path / "driver.sock"
    monkeypatch.setattr(gui.sys, "platform", "linux")
    monkeypatch.setattr(gui.os, "geteuid", lambda: 0)
    monkeypatch.setattr(gui, "_LINUX_SOCKET", str(socket))
    monkeypatch.setattr(gui, "_server", None)
    monkeypatch.delenv("ORBIT_CUA_DRIVER_SOCKET", raising=False)
    monkeypatch.setattr(gui.shutil, "which", lambda name: "/usr/bin/cua-driver")
    monkeypatch.setattr(gui, "open", lambda *_: io.BytesIO(), raising=False)  # the server log
    agent = pwd.struct_passwd(("user", "x", 1000, 1000, "", "/home/user", "/bin/sh"))
    real_stat = gui.os.stat

    def stat(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        info = real_stat(path, *args, **kwargs)  # a missing socket still raises
        return type("Stat", (), {"st_uid": 1000})() if str(path) == str(socket) else info

    monkeypatch.setattr(gui.os, "stat", stat)
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: agent)
    monkeypatch.setattr(gui, "session", lambda: (agent, {"HOME": agent.pw_dir, "DISPLAY": ":1"}))
    servers: list[dict[str, str]] = []
    clients: list[dict[str, object]] = []

    class Server:
        def __init__(self, command: list[str], **kwargs: object) -> None:
            assert command[1] == "serve"
            servers.append(kwargs["env"])  # type: ignore[arg-type]
            socket.write_text("")  # the agent's daemon listens now

        def poll(self) -> None:
            return None

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        clients.append(kwargs)
        result = {"structuredContent": {"width": 2, "height": 1}}
        reply = {"jsonrpc": "2.0", "id": 1, "result": result}
        return subprocess.CompletedProcess(command, 0, json.dumps(reply) + "\n", "")

    monkeypatch.setattr(gui.subprocess, "Popen", Server)
    monkeypatch.setattr(gui.subprocess, "run", run)
    assert gui.screen_size() == (2, 1)
    # The only client call came once the daemon was there, as the account that runs it.
    [client] = clients
    assert callable(client["preexec_fn"])
    assert client["env"]["HOME"] == agent.pw_dir  # type: ignore[index]
    [server] = servers
    for env in (client["env"], server):
        assert env["CUA_TELEMETRY_ENABLED"] == "false"  # type: ignore[index]


def test_drag_without_a_start_begins_at_the_cursor(monkeypatch):
    monkeypatch.setattr(gui.sys, "platform", "linux")
    calls = []

    def call(tool, arguments=None):
        calls.append((tool, arguments))
        if tool == "get_cursor_position":
            return {"x": 960, "y": 540}
        if tool == "get_screen_size":
            return {"width": 1920, "height": 1080}
        return {}

    monkeypatch.setattr(gui, "_call", call)
    assert gui.dispatch_actions([{"type": "drag", "to": [750, 750]}]) == 1
    drag = next(arguments for name, arguments in calls if name == "drag")
    assert (drag["from_x"], drag["from_y"]) == (960, 540)
    assert (drag["to_x"], drag["to_y"]) == (1440, 810)


def test_mouse_actions_without_coordinates_use_current_cursor(monkeypatch):
    monkeypatch.setattr(gui.sys, "platform", "linux")
    calls = []

    def call(tool, arguments=None):
        calls.append((tool, arguments))
        if tool == "get_cursor_position":
            return {"x": 80, "y": 30}
        if tool == "get_screen_size":
            return {"width": 200, "height": 100}
        return {}

    monkeypatch.setattr(gui, "_call", call)
    assert (
        gui.dispatch_actions(
            [{"type": "click"}, {"type": "scroll", "direction": "down", "amount": 3}]
        )
        == 2
    )
    performed = [(name, args) for name, args in calls if name in {"click", "scroll"}]
    assert [name for name, _ in performed] == ["click", "scroll"]
    assert all(args["x"] == 80 and args["y"] == 30 for _, args in performed)


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
@pytest.mark.parametrize("action", ["click", "move", "scroll", "drag"])
@pytest.mark.parametrize("backing", [1, 2])
def test_desktop_coordinates_match_each_driver_contract(monkeypatch, platform, action, backing):
    calls = []

    def call(tool, arguments=None):
        calls.append((tool, arguments))
        if tool == "get_screen_size":
            return {"width": 1024, "height": 768, "scale_factor": 1.0}
        if tool == "get_desktop_state":
            return {"screenshot_width": 1024 * backing, "screenshot_height": 768 * backing}
        if tool == "get_cursor_position":
            return {"x": 256, "y": 192}
        return {}

    monkeypatch.setattr(gui.sys, "platform", platform)
    monkeypatch.setattr(gui, "_call", call)
    gui.dispatch_actions([{"type": action, "coordinate": [250, 250], "to": [750, 750]}])
    args = calls[-1][1]
    size = backing if platform == "darwin" else 1
    if action == "drag":
        assert (args["from_x"], args["from_y"]) == (256 * size, 192 * size)
        assert (args["to_x"], args["to_y"]) == (768 * size, 576 * size)
    else:
        assert (args["x"], args["y"]) == (256 * size, 192 * size)
    assert gui.cursor_position() == (250, 250)
    if platform != "darwin":
        assert all(tool != "get_desktop_state" for tool, _ in calls)


@pytest.mark.parametrize("action", ["click", "scroll", "drag"])
def test_macos_current_cursor_is_converted_to_screenshot_pixels(monkeypatch, action):
    calls = []

    def call(tool, arguments=None):
        calls.append((tool, arguments))
        return {
            "get_screen_size": {"width": 1024, "height": 768},
            "get_desktop_state": {"screenshot_width": 2048, "screenshot_height": 1536},
            "get_cursor_position": {"x": 256, "y": 192},
        }.get(tool, {})

    monkeypatch.setattr(gui.sys, "platform", "darwin")
    monkeypatch.setattr(gui, "_call", call)
    gui.dispatch_actions([{"type": action, "to": [750, 750]}])
    args = calls[-1][1]
    keys = ("from_x", "from_y") if action == "drag" else ("x", "y")
    assert tuple(args[k] for k in keys) == (512, 384)


@pytest.mark.parametrize("action", ["click", "move", "scroll", "drag"])
def test_macos_input_takes_native_pixels_when_the_screenshot_is_scaled_down(monkeypatch, action):
    # As Cua Driver 0.38.0 reports a 1024x768-point Retina desktop: it returns a smaller
    # screenshot, but converts input from the display's own pixels.
    state = {
        "screenshot_width": 1366,
        "screenshot_height": 1025,
        "screenshot_original_width": 2048,
        "screenshot_original_height": 1536,
    }
    calls = []

    def call(tool, arguments=None):
        calls.append((tool, arguments))
        return {"get_desktop_state": state}.get(tool, {})

    monkeypatch.setattr(gui.sys, "platform", "darwin")
    monkeypatch.setattr(gui, "_call", call)
    gui.dispatch_actions([{"type": action, "coordinate": [250, 250], "to": [750, 750]}])
    args = calls[-1][1]
    keys = ("from_x", "from_y") if action == "drag" else ("x", "y")
    assert tuple(args[k] for k in keys) == (512, 384)


@pytest.mark.parametrize("width", [None, 0, -1, True, "2048"])
def test_macos_refuses_unknown_screenshot_geometry(monkeypatch, width):
    calls = []

    def call(tool, arguments=None):
        calls.append(tool)
        return {"screenshot_width": width, "screenshot_height": 1536}

    monkeypatch.setattr(gui.sys, "platform", "darwin")
    monkeypatch.setattr(gui, "_call", call)
    with pytest.raises(gui.GuiUnavailable, match="screenshot dimensions"):
        gui.dispatch_actions([{"type": "click", "coordinate": [500, 500]}])
    assert calls == ["get_desktop_state"]


@pytest.mark.parametrize("duration,seconds", [(None, 0.5), (0, 0), (1250, 1.25)])
def test_wait_preserves_explicit_duration(monkeypatch, duration, seconds):
    sleeps = []
    monkeypatch.setattr(gui.time, "sleep", sleeps.append)
    gui.dispatch_actions([{"type": "wait", "duration_ms": duration}])
    assert sleeps == [seconds]


@pytest.mark.parametrize("stored", [False, True])
def test_screenshot_can_return_a_private_file_instead_of_inline_data(monkeypatch, tmp_path, stored):
    import hashlib
    import sys

    from orbit.run.guestd.main import Handler

    png = b"\x89PNG\r\n\x1a\n" + b"pixels" * 800_000
    monkeypatch.setitem(sys.modules, "gui", gui)
    monkeypatch.setattr(gui, "capture_screen", lambda: png)
    path = tmp_path.resolve() / "screenshot.png"
    result = Handler(lambda event: pytest.fail("unexpected output event")).dispatch(
        1, "screenshot", {"path": str(path)} if stored else {}
    )["data"]
    if stored:
        assert result == {"bytes": len(png), "sha256": hashlib.sha256(png).hexdigest()}
        assert path.read_bytes() == png
        assert path.stat().st_mode & 0o777 == 0o600
        with pytest.raises(FileExistsError):
            Handler(lambda event: None).dispatch(2, "screenshot", {"path": str(path)})
    else:
        assert base64.b64decode(result["png_b64"]) == png
        assert not path.exists()


def test_the_variables_of_the_desktop_session_are_read_by_an_isolated_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It runs as root among the agent's processes and files."""
    seen: list[list[str]] = []

    def run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="null")

    monkeypatch.setattr(gui.subprocess, "run", run)
    gui._session_environment(type("Account", (), {"pw_name": "user"})())
    ((python, isolated, code, *_),) = seen
    assert (python, isolated, code) == (gui.sys.executable, "-I", "-c")


def test_an_account_finds_its_own_driver_below_its_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a machine whose desktops are several accounts', each agent's tools reach the Driver
    of its own desktop, which listens in its home, and never a socket another left in /tmp."""
    import socket as sockets

    monkeypatch.setattr(gui.sys, "platform", "linux")
    monkeypatch.setattr(gui.os, "geteuid", lambda: tmp_path.stat().st_uid)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ORBIT_CUA_DRIVER_SOCKET", raising=False)
    path = tmp_path / gui.ACCOUNT_SOCKET
    path.parent.mkdir(parents=True)
    assert gui._socket() == gui._LINUX_SOCKET
    path.write_text("")  # not a socket: not the account's Driver
    assert gui._socket() == gui._LINUX_SOCKET
    path.unlink()
    with sockets.socket(sockets.AF_UNIX) as server:
        server.bind(str(path))
        assert gui._socket() == str(path)
        monkeypatch.setattr(gui.os, "geteuid", lambda: 0)  # root is told where by guestd
        assert gui._socket() == gui._LINUX_SOCKET
        monkeypatch.setenv("ORBIT_CUA_DRIVER_SOCKET", "/given.sock")
        assert gui._socket() == "/given.sock"


def test_guestd_starts_the_driver_at_the_socket_and_log_its_environment_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The socket and log a machine of several desktops names, both below the account's own
    home: the account, not root, clears the one and opens the other."""
    import pwd

    socket = tmp_path / "run" / "cua-driver.sock"
    socket.parent.mkdir()
    socket.write_text("stale")
    monkeypatch.setattr(gui.sys, "platform", "linux")
    monkeypatch.setattr(gui, "_server", None)
    monkeypatch.setenv("ORBIT_CUA_DRIVER_SOCKET", str(socket))
    monkeypatch.setenv("ORBIT_CUA_DRIVER_LOG", str(tmp_path / "driver.log"))
    monkeypatch.setattr(gui.shutil, "which", lambda name: "/usr/bin/cua-driver")
    agent = pwd.struct_passwd(("lane", "x", 61184, 61184, "", str(tmp_path), "/bin/sh"))
    monkeypatch.setattr(gui, "session", lambda: (agent, {"DISPLAY": ":90"}))
    started: list[dict[str, object]] = []

    class Server:
        def __init__(self, command: list[str], **kwargs: object) -> None:
            started.append({"command": command, **kwargs})

        def poll(self) -> None:
            return None

    monkeypatch.setattr(gui.subprocess, "Popen", Server)
    assert gui._start_server()
    [server] = started
    command = server["command"]
    assert command[command.index("--socket") + 1] == str(socket)  # type: ignore[union-attr]
    assert server["stdout"] == server["stderr"] == gui.subprocess.DEVNULL
    assert callable(server["preexec_fn"])
    assert socket.read_text() == "stale"  # left for the account's own start to clear


def test_the_session_bus_named_in_the_environment_is_used_before_tmp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pwd

    agent = pwd.struct_passwd(("lane", "x", 61184, 61184, "", "/home/lane", "/bin/sh"))
    monkeypatch.setattr(pwd, "getpwnam", lambda name: agent)
    monkeypatch.setattr(gui, "_session_environment", lambda account: {"DISPLAY": ":90"})
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/home/lane/.orbit/run/bus")
    _, env = gui.session()
    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/home/lane/.orbit/run/bus"
    assert env["DISPLAY"] == ":90" and env["HOME"] == "/home/lane"


def test_a_windows_account_finds_its_own_driver_pipe_named_in_its_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pipe names are the machine's: on a machine whose desktops are several accounts', each
    agent's tools reach the Driver of its own desktop by the pipe its own profile names."""
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    path = tmp_path / gui.ACCOUNT_PIPE
    path.parent.mkdir(parents=True)
    assert gui._account_pipe() is None
    path.write_text(gui._WINDOWS_PIPE + "-orbit_0a1b2c3d\n")
    assert gui._account_pipe() == gui._WINDOWS_PIPE + "-orbit_0a1b2c3d"
    path.write_text("\\\\.\\pipe\\something-else\n")  # not a Driver's pipe
    assert gui._account_pipe() is None
    path.unlink()
    other = tmp_path / "elsewhere"
    other.write_text(gui._WINDOWS_PIPE + "-orbit_other\n")
    path.symlink_to(other)  # a link is never followed
    assert gui._account_pipe() is None


def test_a_guestd_serving_another_account_calls_the_driver_as_that_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cua Driver answers only the account it serves: a guestd that serves the agent as
    another account (SYSTEM, for a Lane) runs the client through the launcher, which gives it
    the agent's token and environment and the rest of its input."""
    calls: list[tuple[list[str], str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((command, str(kwargs["input"])))
        reply = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"width": 2}}}
        return subprocess.CompletedProcess(command, 0, json.dumps(reply) + "\n", "")

    monkeypatch.setattr(gui, "_binary", lambda: r"C:\ProgramData\Orbit\cua-driver\cua-driver.exe")
    monkeypatch.setenv("ORBIT_CUA_DRIVER_SOCKET", r"\\.\pipe\orbit-cua-driver-orbit_0a1b2c3d")
    monkeypatch.setattr(gui.subprocess, "run", run)
    monkeypatch.setattr(gui, "served_account", lambda: "orbit_0a1b2c3d")
    monkeypatch.setattr(gui.os, "name", "nt")
    gui._invoke("get_screen_size", None)
    monkeypatch.undo()
    [(command, given)] = calls
    assert command[1:3] == ["-I", "-S"] and command[3].endswith("windows.py")
    first, *messages = given.splitlines()
    request = json.loads(first)
    assert request["account"] is True and request["stdin"] is True
    assert request["argv"][1:] == ["mcp", "--socket", r"\\.\pipe\orbit-cua-driver-orbit_0a1b2c3d"]
    assert request["env"] == {"CUA_TELEMETRY_ENABLED": "false"}
    assert json.loads(messages[-1])["params"]["name"] == "get_screen_size"


def test_the_windows_launcher_reads_only_its_request_and_merges_the_accounts_variables() -> None:
    """The command inherits the launcher's input past the request's line, and the account's
    own variables sit under the request's, whose names Windows compares without case."""
    import os

    from orbit.run.guestd import windows

    reader, writer = os.pipe()
    os.write(writer, b'{"argv": ["x"]}\nfor the command\n')
    os.close(writer)
    try:
        assert windows._request(reader) == {"argv": ["x"]}
        assert os.read(reader, 100) == b"for the command\n"
    finally:
        os.close(reader)
    merged = windows._merged(
        {"Path": "C:\\Windows", "USERPROFILE": "C:\\Users\\lane", "TEMP": "C:\\t"},
        {"PATH": "C:\\tools", "ORBIT_EPISODE_ID": "e"},
    )
    assert merged == {
        "USERPROFILE": "C:\\Users\\lane",
        "TEMP": "C:\\t",
        "PATH": "C:\\tools",
        "ORBIT_EPISODE_ID": "e",
    }
    assert windows._variable(merged, "path") == "C:\\tools"
