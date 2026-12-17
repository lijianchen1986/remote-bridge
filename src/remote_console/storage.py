from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Iterator


class EventStore:
    """Append-only JSON Lines event store with one writer per conversation."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    def path(self, conversation_id: str) -> Path:
        if not conversation_id.replace("-", "").isalnum():
            raise ValueError("invalid conversation id")
        return self.directory / f"{conversation_id}.jsonl"

    def _lock_for(self, conversation_id: str) -> threading.RLock:
        with self._locks_guard:
            return self._locks.setdefault(conversation_id, threading.RLock())

    def repair(self, conversation_id: str) -> int:
        """Discard only an incomplete trailing record and return the latest seq."""
        path = self.path(conversation_id)
        if not path.exists():
            return 0
        last_seq = 0
        valid_bytes = 0
        with path.open("rb") as handle:
            for raw in handle:
                try:
                    event = json.loads(raw.decode("utf-8"))
                    seq = int(event["seq"])
                    if seq != last_seq + 1:
                        break
                except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                    break
                last_seq = seq
                valid_bytes += len(raw)
        if valid_bytes != path.stat().st_size:
            with path.open("r+b") as handle:
                handle.truncate(valid_bytes)
                handle.flush()
                os.fsync(handle.fileno())
        return last_seq

    def append(self, conversation_id: str, event: dict[str, Any]) -> None:
        path = self.path(conversation_id)
        payload = (
            json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        with self._lock_for(conversation_id):
            with path.open("ab") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())

    def iter_events(
        self, conversation_id: str, after_seq: int = 0
    ) -> Iterator[dict[str, Any]]:
        path = self.path(conversation_id)
        if not path.exists():
            return
        with self._lock_for(conversation_id):
            with path.open("rb") as handle:
                for raw in handle:
                    try:
                        event = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        break
                    if int(event.get("seq", 0)) > after_seq:
                        yield event

    def read_events(
        self,
        conversation_id: str,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        result: list[dict[str, Any]] = []
        has_more = False
        for event in self.iter_events(conversation_id, after_seq):
            if limit is not None and len(result) >= limit:
                has_more = True
                break
            result.append(event)
        return result, has_more

    def delete(self, conversation_id: str) -> None:
        path = self.path(conversation_id)
        with self._lock_for(conversation_id):
            try:
                path.unlink()
            except FileNotFoundError:
                pass

