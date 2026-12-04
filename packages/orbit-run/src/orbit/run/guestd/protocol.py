"""Wire protocol for the guest service.

JSON Lines in both directions. One request per line, one terminal response per request,
optional interim events in between for streamed operations.

While the Host waits for a reply, it writes ``{"op": "keepalive"}`` whenever it has
written nothing on the connection for ``KEEPALIVE_SEC``, and guestd skips such a line
wherever it reads one. A relay may close a connection on which the Host has sent nothing
for long, and an agent's command can run for hours with nothing to send it.

A ``put_tree`` request is followed by a body: one header line per entry, each naming the
request id, and a ``file`` header is followed by exactly ``size`` raw bytes. The body ends
with ``{"id": n, "end": true}``, or ``{"id": n, "abort": reason}`` when the sender cannot
finish. Raw bytes keep a bulk upload at pipe speed instead of base64-in-JSON speed.

Standard library only, and no engine imports: this module is copied into images whose
Python we do not control.
"""

from __future__ import annotations

import json
from typing import Any

PROTOCOL_VERSION = 3

MAX_LINE_BYTES = 8 * 1024 * 1024
CHUNK_BYTES = 4 * 1024 * 1024
KEEPALIVE = "keepalive"
#: The longest the Host waits for a reply without writing on the connection, well inside
#: the idle limits of the relays a session crosses.
KEEPALIVE_SEC = 60
#: Orbit's own room on the Sandbox's disk, a file the agent's ``storage_mb`` does not reach,
#: by operating system: sized so that the disk shows the agent its ``storage_mb`` free, at
#: least ``RESERVE_MB`` of it, and freed when Orbit's own files need the room.
RESERVE = {
    "linux": "/opt/orbit/reserve",
    "macos": "/opt/orbit/reserve",
    "windows": r"C:\ProgramData\Orbit\reserve",
}
RESERVE_MB = 256
#: Left free beside a Sandbox's ``storage_mb`` when Orbit's reserve is sized: what the guest's
#: own processes and Orbit write in the minutes after the Sandbox is ready, which the agent
#: would otherwise find gone from its room.
READY_MARGIN_MB = 64

# Error codes are part of the contract: the host maps them to typed failures.
ERR_BAD_REQUEST = "bad_request"
ERR_NOT_FOUND = "not_found"
ERR_PERMISSION = "permission"
ERR_TIMEOUT = "timeout"
ERR_UNSUPPORTED = "unsupported"
ERR_INTERNAL = "internal"
ERR_UNAUTHORIZED = "unauthorized"
#: The Sandbox's disk is full: a write failed with ENOSPC, or EDQUOT where a quota holds it.
ERR_NO_SPACE = "no_space"


class ProtocolError(Exception):
    """A malformed or unsupported message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def encode(payload: dict[str, Any]) -> str:
    """Serialise one message as a single line."""
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(line.encode("utf-8")) > MAX_LINE_BYTES:
        raise ProtocolError(ERR_BAD_REQUEST, "message exceeds the line limit; chunk it")
    return line


def decode(line: str) -> dict[str, Any]:
    """Parse one message line."""
    try:
        payload = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ProtocolError(ERR_BAD_REQUEST, f"invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ProtocolError(ERR_BAD_REQUEST, "message must be a JSON object")
    return payload


def request(req_id: int, op: str, **params: Any) -> dict[str, Any]:
    return {"id": req_id, "op": op, "params": params}


def ok(req_id: int, **data: Any) -> dict[str, Any]:
    return {"id": req_id, "ok": True, "data": data}


def err(req_id: int, code: str, message: str) -> dict[str, Any]:
    return {"id": req_id, "ok": False, "error": {"code": code, "message": message}}


def event(req_id: int, name: str, **data: Any) -> dict[str, Any]:
    return {"id": req_id, "event": name, "data": data}
