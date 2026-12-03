"""Cross-platform desktop capture and input through Cua Driver, or, for a Mac account whose
login session is one of several on the Mac, through that account's screen relay
(``screen.py``), which reaches its session alone over Screen Sharing."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import time
from typing import Any

COORDINATE_SPACE = 1000
#: Where guestd's Cua Driver server listens on Linux, and writes what it prints, unless its
#: environment names a socket (``ORBIT_CUA_DRIVER_SOCKET``) and a log
#: (``ORBIT_CUA_DRIVER_LOG``) of the machine's own.
_LINUX_SOCKET = "/tmp/orbit-cua-driver.sock"
_LINUX_LOG = "/tmp/orbit-cua-driver.log"
#: Where a Linux account whose desktop is one of several on a machine has its own Driver
#: listen, below its home: an agent's ``cua-desktop`` tools find it there, since its CLI
#: may hand them only ``HOME`` and ``PATH`` of the variables that name the account's.
ACCOUNT_SOCKET = ".orbit/run/cua-driver.sock"
#: Where a Mac account whose login session is one of several on the Mac reaches the screen
#: relay that serves that session (``screen.py``), below its home: a link there to the
#: relay's socket, which its ``cua-desktop`` tools find, while guestd, root, is told it by
#: ``ORBIT_SCREEN_SOCKET``.
SCREEN_SOCKET = ".orbit/run/screen.sock"
#: The pipe the Windows boot service (``service.py``) has Cua Driver serve on.
_WINDOWS_PIPE = r"\\.\pipe\orbit-cua-driver"
#: Where a Windows account whose desktop is one of several on a machine names its own
#: Driver's pipe, below its profile, which only it and the system write: pipe names are the
#: machine's, so each such Driver serves on one of its own.
ACCOUNT_PIPE = ".orbit/run/cua-driver.pipe"
#: Where the framework installs Cua Driver on Windows; a Linux image has it on PATH.
_WINDOWS_DRIVER = os.path.join(
    os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "Orbit", "cua-driver", "cua-driver.exe"
)
#: The alias systemd links when a display manager (GDM, LightDM, SDDM) is enabled.
_DISPLAY_MANAGER = "/etc/systemd/system/display-manager.service"
#: What Cua Driver takes from the session it drives.
_SESSION_KEYS = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
)
#: What every Cua Driver process the framework starts, or the agent's ``cua-desktop`` tools
#: run, is given: otherwise it reports usage to PostHog and keeps that state in
#: ``$HOME/.cua-driver``. Its server's update check stays, since 0.38.0 turns that off only
#: through a configuration file in the same directory.
DRIVER_ENVIRONMENT = {"CUA_TELEMETRY_ENABLED": "false"}
_server: subprocess.Popen[bytes] | None = None


class GuiUnavailable(RuntimeError):
    """The desktop cannot be reached: no Cua Driver service answers, or no screen relay where
    one serves the account."""


class ActionFailed(GuiUnavailable):
    """Cua Driver, or the account's screen relay, ran the action and reported that it
    failed."""


class DesktopIdentityError(GuiUnavailable):
    """The configured desktop does not belong to the task account."""


def probe_macos_desktop(agent_user: str, driver_path: str, socket_path: str) -> None:
    """Capture through the same client as agent tools, as the actual task account.

    A socket's owner is a prerequisite, not an attestation of the server process's
    identity. The Provider starts the authorized Driver in this login session as each
    sandbox boots. This probe neither changes TCC grants nor starts a service in another
    session.
    """
    import pwd

    if sys.platform != "darwin":
        raise DesktopIdentityError("the desktop probe requires macOS")
    try:
        uid = pwd.getpwnam(agent_user).pw_uid
    except KeyError as exc:
        raise DesktopIdentityError("the task account does not exist") from exc
    if uid == 0 or os.geteuid() != uid:
        raise DesktopIdentityError("the desktop probe must execute as the non-root task account")
    if _binary() != driver_path or _socket() != socket_path:
        raise DesktopIdentityError("agent and framework desktop configuration differ")
    try:
        console_uid = os.stat("/dev/console").st_uid
        if console_uid == 0:
            raise GuiUnavailable("the task account has no logged-in desktop yet")
        if console_uid != uid:
            raise DesktopIdentityError("the console desktop belongs to a different task account")
        socket_info = os.lstat(socket_path)
        if not stat.S_ISSOCK(socket_info.st_mode):
            raise DesktopIdentityError("the configured Driver path must be a Unix socket")
        if socket_info.st_uid != uid:
            raise DesktopIdentityError("the Driver socket owner differs from the task account")
    except OSError as exc:
        raise GuiUnavailable(f"the desktop console or socket is not accessible: {exc}") from exc
    if not capture_screen().startswith(b"\x89PNG\r\n\x1a\n"):
        raise GuiUnavailable("the Driver did not return a PNG desktop capture")


def _binary() -> str:
    configured = os.environ.get("ORBIT_CUA_DRIVER")
    if not configured and os.name == "nt" and os.path.isfile(_WINDOWS_DRIVER):
        configured = _WINDOWS_DRIVER
    found = configured or shutil.which("cua-driver") or shutil.which("cua-driver.exe")
    if not found:
        raise GuiUnavailable("cua-driver is not installed in this image")
    return found


def has_desktop() -> bool:
    """Whether this sandbox is configured to show a desktop, decided before anything starts.

    A Linux virtual machine has one when its systemd enables a display manager. A container has
    one when its image sets ``DISPLAY`` or ``WAYLAND_DISPLAY``: that is how a desktop image
    tells its processes where to draw, while an image that ships X only as a tool, such as
    Xvfb for a headless browser, does not. Windows always draws one, and it is Orbit's to
    drive once the framework has installed Cua Driver, as in every Task image; the bare
    base, booted only to build a Task image, has none to wait for. On macOS the Provider
    declares one by naming the Driver's socket (``ORBIT_CUA_DRIVER_SOCKET``) in every
    sandbox the agent works in, or the account's screen relay (``ORBIT_SCREEN_SOCKET``); a
    verifier or ``build.sh`` VM has none.
    """
    if os.name == "nt":
        return os.path.isfile(_WINDOWS_DRIVER)
    if sys.platform == "darwin":
        if os.environ.get("ORBIT_SCREEN_SOCKET"):
            return True
        # The Provider starts the framework's Driver in the agent's login session, which the
        # image signs in at boot. Declaring it does not attest capture; readiness probes it.
        if not os.environ.get("ORBIT_CUA_DRIVER_SOCKET"):
            return False
        try:
            _binary()
        except GuiUnavailable:
            return False
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) or os.path.lexists(
        _DISPLAY_MANAGER
    )


def _call(tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """The tool's structured result, or ``{}`` when it answers with text alone."""
    structured = _result(tool, arguments).get("structuredContent")
    return structured if isinstance(structured, dict) else {}


def _result(tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        return _invoke(tool, arguments)
    except ActionFailed:
        raise
    except GuiUnavailable:
        if not _start_server():
            raise
        return _invoke(tool, arguments)


def _invoke(tool: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    """One tool call through the driver's MCP proxy; the MCP result of a tool that succeeded.

    ``cua-driver call`` exits 0 whatever the tool says and prints its text when there is no
    structured result, which some successes (a scroll) and every failure are; MCP marks a
    failure with ``isError``.
    """
    command = [_binary(), "mcp"]
    socket = _socket()
    if socket:
        command += ["--socket", socket]
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "orbit-guestd", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments or {}},
        },
    ]
    client = _as_daemon_owner(socket)
    stdin = "".join(json.dumps(message) + "\n" for message in messages)
    if os.name == "nt" and served_account():
        # Cua Driver answers only the account it serves, which this guestd is not: the
        # client runs as that account, with its own environment and token (``windows.py``).
        launcher = os.path.join(os.path.dirname(os.path.abspath(__file__)), "windows.py")
        request = {"argv": command, "env": dict(DRIVER_ENVIRONMENT), "account": True, "stdin": True}
        stdin = json.dumps(request) + "\n" + stdin
        command = [sys.executable, "-I", "-S", launcher]
    try:
        result = subprocess.run(
            command,
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            **client,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GuiUnavailable(f"cua-driver {tool} failed: {exc}") from exc
    answer = next((reply for reply in _replies(result.stdout) if reply.get("id") == 1), None)
    if answer is None or not isinstance(answer.get("result"), dict):
        problem = (answer or {}).get("error") or result.stderr.strip()[-300:] or result.returncode
        raise GuiUnavailable(f"cua-driver {tool} failed: {problem}")
    outcome = answer["result"]
    if outcome.get("isError"):
        said = " ".join(
            str(part.get("text", ""))
            for part in outcome.get("content") or []
            if isinstance(part, dict) and part.get("type") == "text"
        )
        raise ActionFailed(f"cua-driver {tool} failed: {said.strip() or 'no reason given'}")
    return outcome


def _as_daemon_owner(socket: str | None) -> dict[str, Any]:
    """Run the client as the account that owns the daemon's socket, usually the agent's.

    Cua Driver answers only its own account, and guestd runs as root on Linux and macOS.
    With no daemon yet there is nothing to ask, so the call fails without running the client
    until one is started: run as root with the image's ``HOME``, the agent's, the client
    would leave files of root's there.
    """
    env = dict(os.environ, **DRIVER_ENVIRONMENT)
    if os.name == "nt" or not socket or os.geteuid() != 0:
        return {"env": env}
    try:
        owner = os.stat(socket).st_uid
    except OSError as exc:
        raise GuiUnavailable(f"no Cua Driver daemon listens at {socket}") from exc
    if owner == 0:
        return {"env": env}
    import pwd

    account = pwd.getpwuid(owner)
    env.update(HOME=account.pw_dir, USER=account.pw_name, LOGNAME=account.pw_name)
    return {"env": env, "preexec_fn": _demote(account)}


def _replies(output: str) -> list[dict[str, Any]]:
    replies = []
    for line in output.splitlines():
        with contextlib.suppress(json.JSONDecodeError):
            reply = json.loads(line)
            if isinstance(reply, dict):
                replies.append(reply)
    return replies


def _socket() -> str | None:
    configured = os.environ.get("ORBIT_CUA_DRIVER_SOCKET")
    if configured:
        return configured
    if os.name == "nt":
        return _account_pipe() or _WINDOWS_PIPE
    return _account_socket() or _LINUX_SOCKET


def served_account() -> str | None:
    """On Windows, the agent's account where this process serves it as another account, as
    SYSTEM serves a Lane of a machine of several desktops: ``ORBIT_AGENT_USER`` names one
    other than the account of this process's own token. None where it is that account."""
    named = os.environ.get("ORBIT_AGENT_USER", "")
    if os.name != "nt" or not named:
        return None
    import ctypes

    size = ctypes.c_ulong(257)
    buffer = ctypes.create_unicode_buffer(size.value)
    if not ctypes.WinDLL("advapi32").GetUserNameW(buffer, ctypes.byref(size)):
        return None
    return named if buffer.value.casefold() != named.casefold() else None


def _account_pipe() -> str | None:
    """The Driver pipe this account's profile names, where it has one of its own on Windows:
    a regular file in its own profile, never a link."""
    path = os.path.join(os.environ.get("USERPROFILE") or os.path.expanduser("~"), ACCOUNT_PIPE)
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        with open(path, encoding="utf-8") as handle:
            named = handle.readline().strip()
    except (OSError, UnicodeDecodeError):
        return None
    return named if named.startswith(_WINDOWS_PIPE + "-") else None


def _account_socket() -> str | None:
    """The Driver socket of the account this runs as, where it has one of its own on Linux:
    a socket in its own home that it owns, never one another account could have left."""
    if sys.platform == "darwin" or os.geteuid() == 0:
        return None
    path = os.path.join(os.path.expanduser("~"), ACCOUNT_SOCKET)
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return path if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid() else None


def _start_server() -> bool:
    """Start Cua Driver inside the agent's desktop session; True if one was started.

    The image only has to run a desktop: the engine installed Cua Driver, and guestd
    starts it as the agent account with the environment of that account's session, so
    capture and input reach the screen the agent sees, at the socket and log its
    environment names or at Orbit's own. Windows starts it with the session, and on macOS
    the Orchard Provider starts it as each sandbox boots.
    """
    global _server
    if os.name == "nt" or sys.platform == "darwin":
        return False
    if _server is not None and _server.poll() is None:
        return False
    account, env = session()
    socket = os.environ.get("ORBIT_CUA_DRIVER_SOCKET") or _LINUX_SOCKET
    log = os.environ.get("ORBIT_CUA_DRIVER_LOG") or _LINUX_LOG
    demote = _demote(account)

    def start() -> None:
        # As the account: a stale socket and the log are below a directory it may own, so
        # neither is unlinked or opened by root, which would follow a link it put there.
        demote()
        with contextlib.suppress(OSError):
            os.unlink(socket)
        with contextlib.suppress(OSError):
            output = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            os.dup2(output, 1)
            os.dup2(output, 2)
            os.close(output)

    try:
        _server = subprocess.Popen(
            [
                _binary(),
                "serve",
                "--socket",
                socket,
                "--permission-mode",
                "unrestricted",
                "--dangerously-bypass-approvals",
            ],
            env=env | DRIVER_ENVIRONMENT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            preexec_fn=start,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GuiUnavailable(f"cua-driver could not be started: {exc}") from exc
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and _server.poll() is None:
        if os.path.exists(socket):
            return True
        time.sleep(0.2)
    raise GuiUnavailable("cua-driver did not start in the desktop session")


#: Run as the agent account, to which it drops itself: reading another account's process
#: environment needs CAP_SYS_PTRACE, which a container's root does not have, but an account
#: reads its own.
#: It also reports whether the session has reached its window manager or shell, because an
#: X server answers screenshots long before the desktop the agent will use is drawn.
_SESSION_SCAN = """
import json, os, pwd, sys
if os.geteuid() == 0:
    # Everything is imported first: the interpreter's own files are root's alone.
    account = pwd.getpwnam(sys.argv[1])
    os.initgroups(account.pw_name, account.pw_gid)
    os.setgid(account.pw_gid)
    os.setuid(account.pw_uid)
shells = set(sys.argv[2].split(","))
keys = set(sys.argv[3:])
best, shell = None, False
for name in os.listdir("/proc"):
    if not name.isdigit():
        continue
    try:
        if os.stat("/proc/" + name).st_uid != os.getuid():
            continue
        with open("/proc/" + name + "/comm") as handle:
            shell = shell or handle.read().strip() in shells
        with open("/proc/" + name + "/environ", "rb") as handle:
            raw = handle.read()
    except OSError:
        continue
    env = dict(i.split("=", 1) for i in raw.decode("utf-8", "replace").split("\\0") if "=" in i)
    if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        continue
    score = sum(key in env for key in keys)
    if best is None or score > best[0]:
        best = (score, env)
print(json.dumps(best[1] if best and shell else None))
"""
#: Window managers and desktop shells; one of them running means the desktop is drawn.
_SHELLS = (
    "gnome-shell",
    "mutter",
    "xfwm4",
    "xfce4-session",
    "kwin_x11",
    "kwin_wayland",
    "plasmashell",
    "openbox",
    "fluxbox",
    "i3",
    "sway",
    "marco",
    "metacity",
    "muffin",
    "cinnamon",
    "budgie-wm",
    "icewm",
    "fvwm",
    "jwm",
)


def session() -> tuple[Any, dict[str, str]]:
    """The agent account on Linux, and what a program it starts in its desktop session needs
    from that session's environment."""
    import pwd

    try:
        account = pwd.getpwnam(os.environ.get("ORBIT_AGENT_USER") or "user")
    except KeyError as exc:
        raise GuiUnavailable("the agent account does not exist in this image") from exc
    found = _session_environment(account)
    if found is None:
        raise GuiUnavailable("the agent account's desktop session is still starting")
    env = {key: found[key] for key in _SESSION_KEYS if key in found}
    env.update(
        HOME=account.pw_dir,
        USER=account.pw_name,
        LOGNAME=account.pw_name,
        PATH=found.get("PATH") or "/usr/local/bin:/usr/bin:/bin",
    )
    if "DBUS_SESSION_BUS_ADDRESS" not in env:
        if given := os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
            # Named by the machine's own environment: a file in /tmp is anyone's to write.
            env["DBUS_SESSION_BUS_ADDRESS"] = given
        else:
            try:
                with open("/tmp/dbus-session-bus-address") as handle:
                    if address := handle.read().strip():
                        env["DBUS_SESSION_BUS_ADDRESS"] = address
            except OSError:
                pass
    return account, env


def _session_environment(account: Any) -> dict[str, str] | None:
    """The environment of the account's desktop session, read from its own processes."""
    try:
        result = subprocess.run(
            [
                # Isolated, as guestd itself is: it runs as root in a directory and with
                # variables the agent's processes may have chosen.
                sys.executable,
                "-I",
                "-c",
                _SESSION_SCAN,
                account.pw_name,
                ",".join(_SHELLS),
                *_SESSION_KEYS,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        found = json.loads(result.stdout or "null")
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None
    return found if isinstance(found, dict) else None


def _demote(account: Any):  # type: ignore[no-untyped-def]
    def demote() -> None:
        os.setgid(account.pw_gid)
        os.initgroups(account.pw_name, account.pw_gid)
        os.setuid(account.pw_uid)

    return demote


def available() -> bool:
    try:
        screen_size()
    except GuiUnavailable:
        return False
    return True


def screen_size() -> tuple[int, int]:
    if _screen_socket():
        size = _screen({"op": "size"})
        return int(size["width"]), int(size["height"])
    payload = _call("get_screen_size")
    try:
        return int(payload["width"]), int(payload["height"])
    except (KeyError, TypeError, ValueError) as exc:
        raise GuiUnavailable("cua-driver get_screen_size omitted width or height") from exc


def _to_pixels(coordinate: list[int] | tuple[int, int]) -> tuple[int, int]:
    if sys.platform == "darwin":
        # macOS desktop input takes the display's native pixels, which the Driver converts
        # to points itself; get_screen_size and get_cursor_position return points, and
        # its scale_factor can under-report Retina. The screenshot it returns may be
        # scaled down, so the native size is its original one when it gives that.
        payload = _call("get_desktop_state")
        width = payload.get("screenshot_original_width", payload.get("screenshot_width"))
        height = payload.get("screenshot_original_height", payload.get("screenshot_height"))
        if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
            raise GuiUnavailable("cua-driver omitted valid desktop screenshot dimensions")
    else:
        width, height = screen_size()
    x, y = coordinate
    return round(x * width / COORDINATE_SPACE), round(y * height / COORDINATE_SPACE)


def cursor_position() -> tuple[int, int]:
    if _screen_socket():
        width, height = screen_size()
        at = _screen({"op": "cursor"})
        return (
            round(int(at["x"]) * COORDINATE_SPACE / width),
            round(int(at["y"]) * COORDINATE_SPACE / height),
        )
    payload = _call("get_cursor_position")
    width, height = screen_size()
    try:
        return (
            round(float(payload["x"]) * COORDINATE_SPACE / width),
            round(float(payload["y"]) * COORDINATE_SPACE / height),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise GuiUnavailable("cua-driver did not report a cursor position") from exc


def capture_screen(max_dimension: int | None = None) -> bytes:
    """A PNG of the whole screen, scaled down to ``max_dimension`` on its longest side.

    The Driver maps later desktop coordinates read off a scaled capture back to the screen,
    but only within the MCP connection that took it; each call here opens its own, so input
    keeps the screen's own coordinates.
    """
    if _screen_socket():
        captured = _screen({"op": "capture", "max_dimension": max_dimension})
        try:
            return base64.b64decode(str(captured["png"]), validate=True)
        except (KeyError, ValueError) as exc:
            raise GuiUnavailable("the screen relay returned an invalid screenshot") from exc
    arguments = {"max_image_dimension": max_dimension} if max_dimension else None
    for part in _result("get_desktop_state", arguments).get("content") or []:
        if isinstance(part, dict) and part.get("type") == "image":
            try:
                return base64.b64decode(str(part.get("data")), validate=True)
            except ValueError as exc:
                raise GuiUnavailable("cua-driver returned an invalid screenshot") from exc
    raise GuiUnavailable("cua-driver get_desktop_state returned no screenshot")


def _point(action: dict[str, Any], key: str = "coordinate") -> tuple[int, int]:
    coordinate = action.get(key)
    if coordinate is None and key == "coordinate":
        coordinate = cursor_position()
    if not isinstance(coordinate, (list, tuple)) or len(coordinate) != 2:
        raise GuiUnavailable(f"desktop action requires a two-value {key}")
    return _to_pixels(coordinate)


def _pointer(arguments: dict[str, Any]) -> dict[str, Any]:
    """A desktop pointer action, which on macOS must say that nobody else uses this screen.

    There Cua Driver otherwise refuses to move the real pointer over a background app's
    window, since that would take the pointer from a person at the Mac.
    """
    arguments["scope"] = "desktop"
    if sys.platform == "darwin":
        arguments["delivery_mode"] = "foreground"
    return arguments


def dispatch_actions(actions: list[dict[str, Any]]) -> int:
    if _screen_socket():
        return _dispatch_to_screen(actions)
    applied = 0
    for action in actions:
        kind = action.get("type")
        if kind in {"click", "double_click", "right_click"}:
            x, y = _point(action)
            _call(
                "click",
                _pointer(
                    {
                        "x": x,
                        "y": y,
                        "button": "right"
                        if kind == "right_click"
                        else action.get("button", "left"),
                        "count": 2 if kind == "double_click" else int(action.get("clicks") or 1),
                    }
                ),
            )
        elif kind == "move":
            x, y = _point(action)
            _call("move_cursor", _pointer({"x": x, "y": y}))
        elif kind == "drag":
            end_x, end_y = _point(action, "to")
            start_x, start_y = _to_pixels(action.get("coordinate") or cursor_position())
            _call(
                "drag",
                _pointer(
                    {
                        "from_x": start_x,
                        "from_y": start_y,
                        "to_x": end_x,
                        "to_y": end_y,
                        "button": action.get("button", "left"),
                    }
                ),
            )
        elif kind == "scroll":
            x, y = _point(action)
            _call(
                "scroll",
                _pointer(
                    {
                        "x": x,
                        "y": y,
                        "direction": action.get("direction", "down"),
                        "amount": max(1, min(50, int(action.get("amount") or 3))),
                    }
                ),
            )
        elif kind == "type":
            _call("type_text", {"text": action.get("text") or "", "scope": "desktop"})
        elif kind == "key":
            keys = [str(key) for key in action.get("keys") or []]
            if len(keys) > 1:
                _call("hotkey", {"keys": keys, "scope": "desktop"})
            elif keys:
                _call("press_key", {"key": keys[0], "scope": "desktop"})
        elif kind == "wait":
            duration = action.get("duration_ms")
            time.sleep((500 if duration is None else duration) / 1000)
        elif kind in {"mouse_down", "mouse_up", "key_down", "key_up"}:
            raise GuiUnavailable(f"cua-driver does not expose the stateful action {kind}")
        else:
            continue
        applied += 1
    return applied


# --- a Mac account's own session, through its screen relay ------------------------------


def _screen_socket() -> str | None:
    """The screen relay of the account whose desktop this is, on a Mac where that account's
    login session is one of several: the one guestd's environment names, or the one in the
    account's own home. Its desktop is then never Cua Driver's, whose input posted from such
    a session reaches the console's."""
    if sys.platform != "darwin":
        return None
    configured = os.environ.get("ORBIT_SCREEN_SOCKET")
    if configured:
        return configured
    if os.geteuid() == 0:
        return None
    # The link to the relay's socket that the Station makes in the account's home.
    path = os.path.join(os.path.expanduser("~"), SCREEN_SOCKET)
    return path if os.path.islink(path) and os.path.exists(path) else None


def peer_uid(connection: socket.socket) -> int:
    """The uid of the process at the other end of a Unix socket on macOS
    (``LOCAL_PEERCRED``, a ``struct xucred``)."""
    raw = connection.getsockopt(0, 0x001, 76)
    return struct.unpack_from("=I", raw, 4)[0]


def _screen(payload: dict[str, Any]) -> dict[str, Any]:
    """One request to the account's screen relay, which runs as root and serves that
    account's session alone; its reply."""
    path = _screen_socket()
    assert path is not None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(120)
            client.connect(path)
            if peer_uid(client) != 0:
                raise GuiUnavailable(f"{path} is not served by the account's screen relay")
            stream = client.makefile("rwb")
            stream.write(json.dumps(payload).encode() + b"\n")
            stream.flush()
            reply = json.loads(stream.readline() or b"null")
    except (OSError, ValueError) as exc:
        raise GuiUnavailable(f"the screen relay did not answer: {exc}") from exc
    if not isinstance(reply, dict):
        raise GuiUnavailable("the screen relay did not answer")
    if not reply.get("ok"):
        raise ActionFailed(f"the screen relay refused: {reply.get('error')}")
    return reply


def _dispatch_to_screen(actions: list[dict[str, Any]]) -> int:
    """The actions, their points in the screen's pixels, through the screen relay, which
    holds pressed keys and buttons between calls as a keyboard and a mouse do."""
    width, height = screen_size()

    def pixels(coordinate: Any, key: str) -> tuple[int, int]:
        if not isinstance(coordinate, (list, tuple)) or len(coordinate) != 2:
            raise GuiUnavailable(f"desktop action requires a two-value {key}")
        x, y = coordinate
        return round(x * width / COORDINATE_SPACE), round(y * height / COORDINATE_SPACE)

    forwarded = []
    for action in actions:
        kind = action.get("type")
        item = {key: value for key, value in action.items() if key not in {"coordinate", "to"}}
        if kind == "drag":
            item["to_x"], item["to_y"] = pixels(action.get("to"), "to")
        elif kind not in {
            "click", "double_click", "right_click", "move", "scroll", "mouse_down",
            "mouse_up", "type", "key", "key_down", "key_up", "wait",
        }:  # fmt: skip
            continue
        if action.get("coordinate") is not None:
            item["x"], item["y"] = pixels(action["coordinate"], "coordinate")
        forwarded.append(item)
    if forwarded:
        _screen({"op": "input", "actions": forwarded})
    return len(forwarded)
