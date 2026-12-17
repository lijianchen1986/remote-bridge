from __future__ import annotations

import queue
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from remote_console.config import Settings
from remote_console.db import Database
from remote_console.security import hash_password
from remote_console.terminal import TerminalProcess


PROMPT = "__RC_PROMPT_71c9__"


class FakeTerminal(TerminalProcess):
    def __init__(self) -> None:
        self._input: queue.Queue[str | None] = queue.Queue()
        self._closed = threading.Event()
        self.writes: list[str] = []
        self.resizes: list[tuple[int, int]] = []
        self.waiting_for_answer = False
        self._input.put("INIT")

    @property
    def pid(self) -> int | None:
        return 4242

    def read(self, size: int = 4096) -> str:
        item = self._input.get(timeout=10)
        if item is None:
            raise EOFError
        if item == "INIT":
            return f"Welcome to fake console\r\n{PROMPT}"
        if item == "QUESTION":
            return "Your name?"
        return item

    def write(self, data: str) -> None:
        if self._closed.is_set():
            raise OSError("closed")
        if data == "\x03":
            self.writes.append(data)
            self.waiting_for_answer = False
            self._input.put(f"^C\r\n{PROMPT}")
            return
        if not data.endswith("\r"):
            return
        text = data[:-1]
        self.writes.append(text)
        if text == "exit":
            self._closed.set()
            self._input.put(None)
            return
        if self.waiting_for_answer:
            self.waiting_for_answer = False
            self._input.put(f"ANSWER:{text}\r\n{PROMPT}")
            return
        if text == "ask":
            self.waiting_for_answer = True
            self._input.put(f"\x1b[1;3H{text}\x1b[1;10H\r\nYour name?")
            return
        if text == "slow":
            self._input.put(f"\x1b[1;3H{text}\x1b[1;10H\r\nworking\r\n{PROMPT}")
            thread = threading.Thread(target=self._finish_slow, daemon=True)
            thread.start()
            return
        self._input.put(
            f"\x1b[1;3H{text}\x1b[1;{len(text) + 4}H"
            f"\x1b[1;{len(text) + 4}H\r\nRESULT:{text}\r\n{PROMPT}"
        )

    def resize(self, cols: int, rows: int) -> None:
        self.resizes.append((cols, rows))

    def _finish_slow(self) -> None:
        time.sleep(0.25)
        if not self._closed.is_set():
            self._input.put("finished\r\n" + PROMPT)

    def is_alive(self) -> bool:
        return not self._closed.is_set()

    def terminate_tree(self) -> None:
        self._closed.set()
        self._input.put(None)

    def close(self) -> None:
        self._closed.set()


def make_settings(
    tmp_path: Path, terminal_factory: Any = FakeTerminal, **overrides: Any
) -> Settings:
    settings = Settings(
        data_dir=tmp_path / "data",
        static_dir=tmp_path / "static",
        default_cwd=tmp_path,
        cookie_secure=False,
        max_output_bytes=100_000,
        **overrides,
    )
    return settings


def seed_owner(settings: Settings) -> tuple[str, str]:
    db = Database(settings.database_path)
    username = "owner"
    password = "correct-horse-battery"
    db.set_owner(username, hash_password(password))
    db.close()
    return username, password


@pytest.fixture
def fake_terminal() -> FakeTerminal:
    return FakeTerminal()

