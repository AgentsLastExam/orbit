"""Cua Driver desktop capture and actions, with guest-native held input."""

from __future__ import annotations

import base64
import contextlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from typing import Any

COORDINATE_SPACE = 1000
#: Where guestd's Cua Driver server listens on Linux.
_LINUX_SOCKET = "/tmp/orbit-cua-driver.sock"
#: The pipe the Windows boot service (``service.py``) has Cua Driver serve on.
_WINDOWS_PIPE = r"\\.\pipe\orbit-cua-driver"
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
    """The image has no reachable Cua Driver desktop service."""


class ActionFailed(GuiUnavailable):
    """The tool failed or may already have acted. Do not restart and replay it."""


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
    sandbox the agent works in; a verifier or ``build.sh`` VM has none.
    """
    if os.name == "nt":
        return os.path.isfile(_WINDOWS_DRIVER)
    if sys.platform == "darwin":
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
    # Desktop typing sends individual keystrokes. Budget 20 ms per character
    # in addition to the normal call timeout, keeping one ordered request.
    timeout = 60.0
    if tool == "type_text" and arguments:
        timeout += 0.02 * len(arguments["text"])
    try:
        result = subprocess.run(
            command,
            input="".join(json.dumps(message) + "\n" for message in messages),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **client,
        )
    except subprocess.TimeoutExpired as exc:
        # Killing the proxy does not cancel work in the Driver.
        raise ActionFailed(
            f"cua-driver {tool} timed out. It may still be running. Check before retrying."
        ) from exc
    except OSError as exc:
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
    return configured or (_WINDOWS_PIPE if os.name == "nt" else _LINUX_SOCKET)


def _start_server() -> bool:
    """Start Cua Driver inside the agent's desktop session; True if one was started.

    The image only has to run a desktop: the engine installed Cua Driver, and guestd
    starts it as the agent account with the environment of that account's session, so
    capture and input reach the screen the agent sees. Windows starts it with the session,
    and on macOS the Orchard Provider starts it as each sandbox boots.
    """
    global _server
    if os.name == "nt" or sys.platform == "darwin" or os.environ.get("ORBIT_CUA_DRIVER_SOCKET"):
        return False
    # The agent's MCP process is a client of guestd's server. It must never
    # unlink that server's socket or try to switch users.
    if os.geteuid() != 0:
        return False
    if _server is not None and _server.poll() is None:
        return False
    account, env = session()
    with contextlib.suppress(FileNotFoundError):
        os.unlink(_LINUX_SOCKET)
    try:
        log = open("/tmp/orbit-cua-driver.log", "ab")  # noqa: SIM115 - handed to the child
        _server = subprocess.Popen(
            [
                _binary(),
                "serve",
                "--socket",
                _LINUX_SOCKET,
                "--permission-mode",
                "unrestricted",
                "--dangerously-bypass-approvals",
            ],
            env=env | DRIVER_ENVIRONMENT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            preexec_fn=_demote(account),
        )
        log.close()
    except (OSError, subprocess.SubprocessError) as exc:
        raise GuiUnavailable(f"cua-driver could not be started: {exc}") from exc
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and _server.poll() is None:
        if os.path.exists(_LINUX_SOCKET):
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
            is_shell = handle.read().strip() in shells
            shell = shell or is_shell
        with open("/proc/" + name + "/environ", "rb") as handle:
            raw = handle.read()
    except OSError:
        continue
    env = dict(i.split("=", 1) for i in raw.decode("utf-8", "replace").split("\\0") if "=" in i)
    if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        continue
    # On a tie prefer the live desktop to a process with the image's default DISPLAY.
    score = (sum(key in env for key in keys), is_shell)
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
)


def session() -> tuple[Any, dict[str, str]]:
    """The agent account on Linux, and what a program it starts in its desktop session needs
    from that session's environment."""
    import pwd

    try:
        uid = os.geteuid()
        account = (
            pwd.getpwuid(uid) if uid else pwd.getpwnam(os.environ.get("ORBIT_AGENT_USER") or "user")
        )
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
    payload = _call("get_screen_size")
    try:
        return int(payload["width"]), int(payload["height"])
    except (KeyError, TypeError, ValueError) as exc:
        raise GuiUnavailable("cua-driver get_screen_size omitted width or height") from exc


def _to_pixels(coordinate: list[int] | tuple[float, float]) -> tuple[int, int]:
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
    # The grid includes its upper edge. A display's last pixel is one short of its size.
    return (
        min(width - 1, round(x * width / COORDINATE_SPACE)),
        min(height - 1, round(y * height / COORDINATE_SPACE)),
    )


def cursor_position() -> tuple[float, float]:
    # Round only when reporting a result in the caller's coordinate system.
    payload = _call("get_cursor_position")
    width, height = screen_size()
    try:
        return (
            float(payload["x"]) * COORDINATE_SPACE / width,
            float(payload["y"]) * COORDINATE_SPACE / height,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise GuiUnavailable("cua-driver did not report a cursor position") from exc


def capture_screen(max_dimension: int | None = None) -> bytes:
    """A PNG of the whole screen, scaled down to ``max_dimension`` on its longest side.

    The Driver maps later desktop coordinates read off a scaled capture back to the screen,
    but only within the MCP connection that took it; each call here opens its own, so input
    keeps the screen's own coordinates.
    """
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


class InputSession:
    """One guestd connection or stdio MCP server owns the inputs it holds."""

    def __init__(self) -> None:
        self.worker: subprocess.Popen[str] | None = None
        self.dragging = False

    def _start(self) -> subprocess.Popen[str]:
        options: dict[str, Any] = {}
        if sys.platform.startswith("linux"):
            # A CLI may filter DISPLAY and XAUTHORITY from its MCP child.
            as_root = os.geteuid() == 0
            if as_root or not os.environ.get("DISPLAY"):
                account, env = session()
                options["env"] = env
                if as_root:
                    options["preexec_fn"] = _demote(account)
        elif sys.platform == "darwin":
            options = _as_daemon_owner(_socket())
            if not os.environ.get("ORBIT_CUA_DRIVER_SOCKET") or (
                os.geteuid() == 0 and "preexec_fn" not in options
            ):
                raise GuiUnavailable("held input requires a logged-in desktop account")
        # Guestd's files are private. Read the program here, then open the
        # desktop in the child under the same account as the Driver.
        with open(os.path.join(os.path.dirname(__file__), "held_input.py")) as source:
            program = source.read()
        return subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", program],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            **options,
        )

    def send(self, action: dict[str, Any]) -> None:
        if self.worker is None:
            self.worker = self._start()
        worker = self.worker
        assert worker.stdin is not None and worker.stdout is not None
        worker.stdin.write(json.dumps(action) + "\n")
        worker.stdin.flush()
        line = worker.stdout.readline(8192)
        if not line:
            raise GuiUnavailable("held input worker stopped unexpectedly")
        reply = json.loads(line)
        if "error" in reply:
            raise ActionFailed(reply["error"])
        self.dragging = any(kind == "mouse" for kind, _ in reply["held"])
        if not reply["held"]:
            self.close()

    def close(self) -> None:
        worker, self.worker = self.worker, None
        self.dragging = False
        if worker is not None:
            with worker:
                assert worker.stdin is not None
                worker.stdin.close()
                try:
                    status = worker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    raise
            if status:
                raise ActionFailed("held input worker could not release all inputs")

    def dispatch_actions(self, actions: list[dict[str, Any]]) -> int:
        try:
            return _dispatch(actions, self)
        except BaseException:
            self.close()
            raise


def _dispatch(actions: list[dict[str, Any]], inputs: InputSession) -> int:
    applied = 0
    for action in actions:
        kind = action.get("type")
        if kind in {
            "click",
            "double_click",
            "right_click",
            "move",
            "drag",
            "scroll",
        } and action.get("keys"):
            # Scope the keys to this gesture, preserving holds from earlier turns.
            inputs.send({"type": "modifiers", "keys": action["keys"]})
            try:
                _dispatch([dict(action, keys=None)], inputs)
            finally:
                inputs.send({"type": "release_modifiers"})
        elif kind == "release_inputs":
            inputs.close()
        elif kind in {"mouse_down", "mouse_up", "key_down", "key_up", "hold_key"} or (
            kind == "key" and inputs.worker
        ):
            inputs.send(action)
        elif kind == "move" and inputs.dragging:
            # CoreGraphics uses points even on Retina.
            if sys.platform == "darwin":
                x, y = action["coordinate"]
                w, h = screen_size()
                point = (
                    min(w - 1, round(x * w / COORDINATE_SPACE)),
                    min(h - 1, round(y * h / COORDINATE_SPACE)),
                )
            else:
                point = _point(action)
            inputs.send({"type": "move", "point": point})
        elif kind in {"click", "double_click", "right_click", "drag"} and inputs.dragging:
            raise ActionFailed("release the held mouse button before a click or drag")
        elif kind == "click" and action.get("button") in {"back", "forward"}:
            _dispatch([{"type": "move", "coordinate": action["coordinate"]}], inputs)
            inputs.send({"type": "mouse_down", "button": action["button"]})
            inputs.send({"type": "mouse_up", "button": action["button"]})
        elif kind == "drag" and action.get("via"):
            button = action.get("button") or "left"
            _dispatch([{"type": "move", "coordinate": action["coordinate"]}], inputs)
            inputs.send({"type": "mouse_down", "button": button})
            _dispatch(
                [{"type": "move", "coordinate": p} for p in [*action["via"], action["to"]]], inputs
            )
            inputs.send({"type": "mouse_up", "button": button})
        elif kind in {"click", "double_click", "right_click"}:
            x, y = _point(action)
            _call(
                "click",
                _pointer(
                    {
                        "x": x,
                        "y": y,
                        "button": "right"
                        if kind == "right_click"
                        else action.get("button") or "left",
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
                        "button": action.get("button") or "left",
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
        else:
            break
        applied += 1
    return applied
