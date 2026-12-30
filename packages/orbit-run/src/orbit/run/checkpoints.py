"""Private recovery state for a single episode job.

Publish the continuation only after its solver and submission have reached shared
storage. Between submissions only the budget changes. Rewinding the files must
never rewind that budget.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from orbit.core.episode import EpisodeContinuation, GatewayAccounting
from orbit.core.errors import ProviderStartError


class _Spend(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round: int
    started: datetime
    stopped: datetime | None = None
    gateway: GatewayAccounting | None
    unsettled: bool = False


def _publish(path: Path, value: BaseModel) -> None:
    # Continuations include old session tokens for redaction. Never expose
    # even the temporary file in the episode's report directory.
    temporary = path.with_suffix(".partial")
    with os.fdopen(os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w") as f:
        f.write(value.model_dump_json())
        f.flush()
        os.fsync(f.fileno())
    temporary.replace(path)


class Checkpoints:
    """The worker writes these files. Only after its loss can the submitter read them."""

    def __init__(self, directory: Path) -> None:
        self.record = directory / "checkpoint.json"
        self.spend = directory / "spend.json"
        self._round: int | None = None
        self._active: _Spend | None = None

    def save(self, record: EpisodeContinuation) -> None:
        _publish(self.record, record)
        self._round = record.turn.round if record.turn.began == "round" else None
        self._active = None

    def start(self, gateway: GatewayAccounting | None) -> None:
        if self._round is not None:
            self._active = _Spend(round=self._round, started=datetime.now(UTC), gateway=gateway)
            _publish(self.spend, self._active)

    def stop(self) -> None:
        if self._active is not None:
            # Collecting the next submission or exporting its disk is not agent time.
            self._active.stopped = datetime.now(UTC)
            _publish(self.spend, self._active)

    def charge(self, gateway: GatewayAccounting, unsettled: bool) -> None:
        if self._active is not None:
            self._active.gateway = gateway
            self._active.unsettled = unsettled
            _publish(self.spend, self._active)

    def clear(self) -> None:
        self._round = self._active = None
        self.record.unlink(missing_ok=True)
        self.spend.unlink(missing_ok=True)

    def load(self, episode_id: str) -> EpisodeContinuation | None:
        """Read the submission even when its budget prevents another attempt."""
        try:
            if not self.record.is_file():
                return None
            saved = EpisodeContinuation.model_validate_json(self.record.read_bytes())
            if saved.episode_id != episode_id:
                raise ProviderStartError("checkpoint belongs to another episode")
            return saved
        except (OSError, ValueError):
            raise ProviderStartError("unreadable episode checkpoint") from None

    def recover(self, episode_id: str, lost: datetime) -> EpisodeContinuation | None:
        """Charge a cut turn through the first observation of loss, before the
        filesystem settling delay or the successor's time in the queue."""
        saved = self.load(episode_id)
        if saved is None or saved.turn.began != "round" or not self.spend.is_file():
            return saved
        try:
            spend = _Spend.model_validate_json(self.spend.read_bytes())
        except (OSError, ValueError):
            raise ProviderStartError("unreadable episode checkpoint") from None
        if spend.round != saved.turn.round:
            return saved
        if spend.unsettled:
            raise ProviderStartError("interrupted model call has unknown token usage")
        if saved.gateway is not None and spend.gateway is None:
            raise ProviderStartError("the interrupted turn is missing its gateway accounting")
        elapsed = ((spend.stopped or lost) - spend.started).total_seconds()
        used = saved.agent_time.used + elapsed
        if elapsed < 0 or used >= saved.agent_time.total:
            raise ProviderStartError("no confirmed agent time left to recover")
        return saved.model_copy(
            update={
                "agent_time": saved.agent_time.model_copy(update={"used": used}),
                "gateway": spend.gateway,
            }
        )
