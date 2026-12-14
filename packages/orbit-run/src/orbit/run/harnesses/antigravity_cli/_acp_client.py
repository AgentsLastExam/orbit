"""One native ACP turn, copied into the Sandbox and run with the framework's Python.

Only the standard library is available here. The official agy executable owns its
tools and conversation; this client delivers the prompt and confirms its result.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import sys
from pathlib import Path
from typing import Any

#: The line with which agy ends a turn whose model call failed, such as
#: "⚠ FAILED_PRECONDITION (code 400): ...". Over ACP it is the only sign of the failure that
#: agy's print mode reports as an error.
FAILED_TURN = re.compile(r"\s*\u26a0 [A-Z_]+ \(code \d+\): ")


class ProtocolError(Exception):
    """An unsuccessful or incomplete native ACP exchange."""


def emit(event: str, **fields: Any) -> None:
    print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def prepare_profile(home: Path, token: str) -> None:
    """The native login file holds only the revocable Gateway episode token."""
    directory = home / ".gemini" / "antigravity-cli"
    directory.mkdir(parents=True, exist_ok=True)
    profile = directory / "antigravity-oauth-token"
    descriptor = os.open(profile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        os.chmod(profile, 0o600)
        json.dump(
            {
                "auth_method": "consumer",
                "id_token_email": "orbit@example.invalid",
                "token": {
                    "access_token": token,
                    "refresh_token": "orbit-episode-token-does-not-refresh",
                    "token_type": "Bearer",
                    # Gateway revocation, not the native OAuth refresher, ends this
                    # placeholder's lifetime. No provider token enters the Sandbox.
                    "expiry": "2099-01-01T00:00:00Z",
                },
            },
            output,
        )


class Client:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.next_id = 0
        self.session_id: str | None = None
        self.response: list[str] = []
        self.prompting = False

    async def send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        await self.process.stdin.drain()

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.next_id += 1
        request_id = self.next_id
        await self.send({"id": request_id, "method": method, "params": params})
        assert self.process.stdout is not None
        while line := await self.process.stdout.readline():
            try:
                message = json.loads(line)
            except (ValueError, UnicodeDecodeError) as error:
                raise ProtocolError("agy emitted invalid ACP JSON") from error
            if not isinstance(message, dict):
                raise ProtocolError("agy emitted a non-object ACP message")
            # Native notifications remain evidence, including incomplete tool calls.
            emit("acp", message=message)
            if "method" in message:
                await self.notification(message)
                continue
            if message.get("id") != request_id:
                raise ProtocolError("agy returned an unexpected ACP response ID")
            if "error" in message:
                raise ProtocolError(f"agy {method} failed: {json.dumps(message['error'])}")
            result = message.get("result")
            if not isinstance(result, dict):
                raise ProtocolError(f"agy {method} returned no ACP result")
            return result
        raise ProtocolError(f"agy closed ACP stdout before completing {method}")

    async def notification(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            raise ProtocolError("agy emitted invalid ACP notification parameters")
        if method == "session/update":
            if self.session_id is not None and params.get("sessionId") != self.session_id:
                raise ProtocolError("agy updated a different ACP session")
            update = params.get("update") or {}
            if isinstance(update, dict) and self.prompting:
                kind = update.get("sessionUpdate")
                content = update.get("content") or {}
                if (
                    kind == "agent_message_chunk"
                    and isinstance(content, dict)
                    and content.get("type") == "text"
                    and isinstance(content.get("text"), str)
                ):
                    self.response.append(content["text"])
        if "id" not in message:
            return
        if method == "session/request_permission":
            # agy's --dangerously-skip-permissions normally handles this itself. ACP
            # clients express that same tool policy with the offered allow-once ID.
            options = params.get("options") or []
            option = next(
                (
                    item.get("optionId")
                    for item in options
                    if isinstance(item, dict) and item.get("kind") == "allow_once"
                ),
                None,
            )
            outcome = (
                {"outcome": "selected", "optionId": option}
                if isinstance(option, str)
                else {"outcome": "cancelled"}
            )
            await self.send({"id": message["id"], "result": {"outcome": outcome}})
            return
        # No Host filesystem or terminal is advertised. agy's own tools in the Sandbox
        # perform these operations, exactly as they do in its print mode.
        await self.send(
            {
                "id": message["id"],
                "error": {"code": -32601, "message": "Unsupported client method"},
            }
        )

    async def turn(self, prompt: str, model: str, resume: str | None) -> None:
        initialized = await self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientInfo": {"name": "orbit", "version": "0.1"},
                "clientCapabilities": {
                    "terminal": False,
                    "fs": {"readTextFile": False, "writeTextFile": False},
                },
            },
        )
        parameters: dict[str, Any] = {"cwd": str(Path.cwd()), "mcpServers": []}
        if resume is not None:
            if not initialized.get("agentCapabilities", {}).get("loadSession"):
                raise ProtocolError("agy does not advertise native ACP session loading")
            self.session_id = resume
            parameters["sessionId"] = resume
        session = await self.request("session/load" if resume else "session/new", parameters)
        native_id = session.get("sessionId", resume)
        if not isinstance(native_id, str) or not native_id:
            raise ProtocolError("agy did not report a native ACP session ID")
        if resume is not None and native_id != resume:
            raise ProtocolError("agy loaded a different ACP session")
        self.session_id = native_id
        emit("init", conversation_id=native_id)
        offered = [
            item.get("modelId")
            for item in session.get("models", {}).get("availableModels", [])
            if isinstance(item, dict)
        ]
        if model not in offered:
            raise ProtocolError(
                f"agy offers no {model} for this login; it offers "
                + (", ".join(map(str, offered)) or "none of the run's model's entries")
            )
        await self.request("session/set_model", {"sessionId": native_id, "modelId": model})
        self.prompting = True
        result = await self.request(
            "session/prompt",
            {"sessionId": native_id, "prompt": [{"type": "text", "text": prompt}]},
        )
        self.prompting = False
        stop = result.get("stopReason")
        if stop not in {"end_turn", "refusal"}:
            raise ProtocolError(f"agy stopped its ACP turn with {stop!r}")
        if self.response and FAILED_TURN.match(self.response[-1]):
            raise ProtocolError(f"agy's turn failed: {self.response[-1].strip()}")
        emit(
            "result",
            result={
                "status": "SUCCESS",
                "conversation_id": native_id,
                "response": "".join(self.response),
            },
        )


async def run(binary: str, prompt_path: str, gateway: str, model: str, resume: str) -> None:
    home = Path(os.environ["HOME"])
    token = os.environ.pop("ORBIT_GATEWAY_TOKEN")
    prepare_profile(home, token)
    prompt = Path(prompt_path).read_bytes().decode("utf-8")
    process = await asyncio.create_subprocess_exec(
        binary,
        "acp",
        "--cloud_code_endpoint",
        gateway,
        "--stdio",
        "--gemini_dir",
        str(home / ".gemini"),
        "--dangerously-skip-permissions",
        "--disable-telemetry",
        "--log-file",
        str(home / ".orbit-harness" / "agy-acp.log"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        # stderr goes into the base Harness's episode-local stderr.log.
        limit=8 * 1024 * 1024,
    )
    client = Client(process)
    try:
        await client.turn(prompt, model, resume or None)
    except Exception as error:
        emit(
            "result",
            result={
                "status": "ERROR",
                "conversation_id": client.session_id,
                "error": str(error),
            },
        )
        raise
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except TimeoutError:
                process.kill()
        await process.wait()


async def main() -> int:
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(signum, task.cancel)
    try:
        await run(*sys.argv[1:])
    except asyncio.CancelledError:
        return 130
    except Exception as error:
        print(f"agy ACP: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
