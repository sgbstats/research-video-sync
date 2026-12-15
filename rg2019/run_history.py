"""Persist run metadata used to replay or resume a workflow."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .state import atomic_write_text

RUN_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
RUN_SCHEMA = 1
RUN_STATUSES = {
    "running", "cancelled", "input_error", "interrupted", "failed",
    "completed", "completed_with_issues",
}


class RunHistoryError(ValueError):
    """A requested run record is missing or invalid."""


class RunHistory:
    def __init__(self, log_dir: Path):
        self.directory = log_dir / "runs"

    def path(self, run_id: str) -> Path:
        if not RUN_ID_PATTERN.fullmatch(run_id):
            raise RunHistoryError(f"Invalid run ID: {run_id!r}")
        return self.directory / f"{run_id}.json"

    def select(self, run_id: str | None = None) -> dict[str, Any] | None:
        if run_id is not None:
            path = self.path(run_id)
            if not path.is_file():
                raise RunHistoryError(f"No saved workflow run matches ID {run_id}.")
            return self._read(path)

        if not self.directory.is_dir():
            return None
        records = [self._read(path) for path in sorted(self.directory.glob("*.json"))]
        if not records:
            return None
        eligible = [record for record in records if record["status"] != "cancelled"]
        if not eligible:
            raise RunHistoryError(
                "Only cancelled workflows are saved; specify a run ID to rerun one."
            )
        return max(eligible, key=lambda record: (record["started_at"], record["run_id"]))

    def create(self, config: dict[str, Any], options: dict[str, Any],
               restarted_from: str | None = None) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        record = {
            "schema": RUN_SCHEMA,
            "run_id": uuid.uuid4().hex,
            "started_at": now,
            "updated_at": now,
            "status": "running",
            "restarted_from": restarted_from,
            "config": config,
            "options": options,
        }
        self.update(record)
        return record

    def update(self, record: dict[str, Any], status: str | None = None) -> None:
        if status is not None:
            record["status"] = status
        record["updated_at"] = datetime.now(timezone.utc).isoformat()
        text = json.dumps(record, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        atomic_write_text(self.path(record["run_id"]), text)

    def _read(self, path: Path) -> dict[str, Any]:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RunHistoryError(f"Cannot read saved workflow run {path.stem}: {exc}") from exc
        if not isinstance(record, dict):
            raise RunHistoryError(f"Saved workflow run {path.stem} is invalid.")
        started_at = record.get("started_at")
        status = record.get("status")
        if (type(record.get("schema")) is not int or record["schema"] != RUN_SCHEMA
                or not isinstance(record.get("run_id"), str)
                or not RUN_ID_PATTERN.fullmatch(path.stem)
                or record["run_id"] != path.stem
                or not isinstance(started_at, str)
                or not isinstance(status, str) or status not in RUN_STATUSES
                or not isinstance(record.get("config"), dict)
                or not isinstance(record.get("options"), dict)):
            raise RunHistoryError(f"Saved workflow run {path.stem} is invalid.")
        try:
            datetime.fromisoformat(started_at)
        except ValueError as exc:
            raise RunHistoryError(f"Saved workflow run {path.stem} has an invalid timestamp.") from exc
        return record
