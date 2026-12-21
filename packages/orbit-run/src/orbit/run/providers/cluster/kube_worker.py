"""Pod-local worker control. Staged alongside worker.py, standard library only.

Only the two trusted containers mount the socket. Pass the existing stdio pipes
directly to the worker process, including guestd's full-duplex transport. No
network listener, shell command from the socket or Kubernetes client is needed.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import socket
import subprocess
import sys
import time
from pathlib import Path

CONTROL = "/run/orbit/control"
COMMANDS = {"supervise", "exec", "block", "open", "load", "export", "drop", "rmi"}


def connect() -> socket.socket:
    peer = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    deadline = time.monotonic() + 120
    while True:
        try:
            peer.connect(CONTROL)
            return peer
        except (FileNotFoundError, ConnectionRefusedError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def run(args: list[str]) -> int:
    """Keep the Worker alive precisely as long as the episode command."""
    with connect() as peer:
        peer.send(b"episode")
        if peer.recv(1) != b"1":
            raise RuntimeError("worker failed to start")
        with subprocess.Popen(args) as process:
            while process.poll() is None:
                if select.select([peer], [], [], 0.25)[0]:
                    process.kill()
                    raise RuntimeError("worker container disconnected")
            return process.returncode


def step(args: list[str]) -> int:
    with connect() as peer:
        socket.send_fds(peer, [json.dumps(args).encode()], [0, 1, 2])
        result = peer.recv(32)
        if not result:
            raise RuntimeError("worker command disconnected")
        return int(result)


def launch(peer: socket.socket, directory: Path) -> subprocess.Popen:
    data, fds, flags, _ = socket.recv_fds(peer, 256 * 1024, 3)
    try:
        args = json.loads(data)
        if len(fds) != 3 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            raise ValueError("incomplete worker request")
        if not isinstance(args, list) or not args or args[0] not in COMMANDS:
            raise ValueError("unknown worker command")
        if args[0] in {"exec", "block", "open", "rmi"} and not args[1].isdecimal():
            raise ValueError("invalid Sandbox index")
        return subprocess.Popen(
            [sys.executable, "-I", "worker.py", *args],
            cwd=directory,
            stdin=fds[0],
            stdout=fds[1],
            stderr=fds[2],
        )
    finally:
        for fd in fds:
            os.close(fd)


def serve(directory: Path) -> None:
    """The first connection owns this episode. Losing a step cancels its process."""
    children: dict[socket.socket, subprocess.Popen] = {}
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
        server.bind(CONTROL)
        server.listen()
        server.settimeout(180)
        owner, _ = server.accept()
        with owner:
            owner.settimeout(10)
            if owner.recv(16) != b"episode":
                raise RuntimeError("expected episode owner")
            owner.send(b"1")
            try:
                while True:
                    ready, _, _ = select.select([owner, server, *children], [], [], 0.1)
                    if owner in ready:
                        return
                    if server in ready:
                        peer, _ = server.accept()
                        peer.settimeout(10)
                        try:
                            children[peer] = launch(peer, directory)
                        except (OSError, ValueError, IndexError, TypeError) as exc:
                            # A client may have been cancelled before sending its pipes.
                            peer.close()
                            print(f"worker rejected request: {exc}", file=sys.stderr)
                    for peer, child in list(children.items()):
                        if peer in ready and child.poll() is None:
                            child.kill()
                        if (code := child.poll()) is not None:
                            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                                peer.send(str(code).encode())
                            peer.close()
                            del children[peer]
            finally:
                for peer, child in children.items():
                    peer.close()
                    child.kill()
                    child.wait()


if __name__ == "__main__":
    mode, *args = sys.argv[1:]
    if mode == "serve":
        serve(Path(__file__).parent.parent / (os.environ["ORBIT_KUBERNETES_JOB"] + "w"))
    elif mode == "run":
        sys.exit(run(args))
    else:
        sys.exit(step(args))
