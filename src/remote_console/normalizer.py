from __future__ import annotations

import base64
import binascii
import re
from collections import deque
from dataclasses import dataclass
from typing import Literal

PROMPT_SENTINEL = "__RC_PROMPT_71c9__"
PROMPT_END = "__RC_PROMPT_END__"
PROMPT_PATTERN = re.compile(
    re.escape(PROMPT_SENTINEL) + r":([A-Za-z0-9+/=]*):" + re.escape(PROMPT_END)
)
PROMPT_LIKE = {">", ">>>", "...", "PS>", "PS C:\\>"}


@dataclass(slots=True)
class OutputUpdate:
    kind: Literal["append", "replace", "prompt"]
    text: str


class PseudoConsoleTextNormalizer:
    """Convert the small, controlled ConPTY stream into plain display lines.

    The backend runs PowerShell with -NonInteractive and a unique prompt marker.
    That keeps the stream line-oriented while still allowing child programs to
    remain interactive. This is intentionally not a full terminal emulator.
    """

    def __init__(self) -> None:
        self._line: list[str] = []
        self._cursor = 0
        self._pending_echoes: deque[tuple[str, str]] = deque()
        self._state = "text"
        self._csi = ""
        self._osc_esc = False
        self._last_prompt_cwd: str | None = None

    def expect_echo(self, text: str) -> None:
        self._pending_echoes.append((text.rstrip("\r\n"), self._visible_line()))

    def feed(self, data: str | bytes) -> list[OutputUpdate]:
        if isinstance(data, bytes):
            data = data.decode("utf-8", errors="replace")
        updates: list[OutputUpdate] = []
        appended: list[str] = []
        for char in data:
            if self._state == "text":
                if char == "\x1b":
                    self._state = "escape"
                elif char == "\r":
                    self._cursor = 0
                elif char == "\n":
                    text = self._commit_line()
                    if text:
                        appended.append(text)
                elif char == "\b":
                    self._cursor = max(0, self._cursor - 1)
                elif char == "\t":
                    next_stop = ((self._cursor // 8) + 1) * 8
                    while len(self._line) < next_stop:
                        self._line.append(" ")
                    self._cursor = next_stop
                elif char >= " " and char != "\x7f":
                    self._put(char)
            elif self._state == "escape":
                if char == "[":
                    self._csi = ""
                    self._state = "csi"
                elif char == "]":
                    self._osc_esc = False
                    self._state = "osc"
                elif char in "()*+":
                    self._state = "charset"
                elif char == "c":
                    self._reset_line()
                    self._state = "text"
                else:
                    self._state = "text"
            elif self._state == "charset":
                self._state = "text"
            elif self._state == "osc":
                if char == "\a":
                    self._state = "text"
                elif self._osc_esc and char == "\\":
                    self._state = "text"
                else:
                    self._osc_esc = char == "\x1b"
            elif self._state == "csi":
                if "@" <= char <= "~":
                    self._handle_csi(self._csi, char)
                    self._state = "text"
                    self._csi = ""
                else:
                    self._csi += char
                    if len(self._csi) > 64:
                        self._state = "text"
                        self._csi = ""
        if appended:
            updates.append(OutputUpdate("append", "".join(appended)))
        raw_line = "".join(self._line)
        prompt_match = PROMPT_PATTERN.search(raw_line)
        if prompt_match:
            try:
                cwd = base64.b64decode(
                    prompt_match.group(1), validate=True
                ).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError, ValueError):
                cwd = ""
            if cwd and cwd != self._last_prompt_cwd:
                self._last_prompt_cwd = cwd
                updates.append(OutputUpdate("prompt", cwd))
        visible = self._visible_line()
        # Prompts are display-state, not conversation output. An active output
        # line without a newline is shown as a replaceable tail so interactive
        # questions and progress text appear immediately without implementing
        # a full terminal screen in the browser.
        if (
            visible
            and PROMPT_SENTINEL not in raw_line
            and not any(
                expected and expected in visible for expected, _ in self._pending_echoes
            )
        ):
            updates.append(OutputUpdate("replace", visible))
        return updates

    def flush(self) -> str | None:
        """Return an unfinished output line when a session ends."""
        text = self._visible_line()
        if not text or PROMPT_SENTINEL in text:
            return None
        return text + "\n"

    def _put(self, char: str) -> None:
        while len(self._line) < self._cursor:
            self._line.append(" ")
        if self._cursor == len(self._line):
            self._line.append(char)
        else:
            self._line[self._cursor] = char
        self._cursor += 1

    def _reset_line(self) -> None:
        self._line.clear()
        self._cursor = 0

    def _visible_line(self) -> str:
        text = "".join(self._line)
        text = PROMPT_PATTERN.sub("", text)
        # While a new marker is arriving across chunks, hide the incomplete
        # marker as well; it is never conversation output.
        if PROMPT_SENTINEL in text:
            text = text.split(PROMPT_SENTINEL, 1)[0]
        return text.rstrip()

    def _commit_line(self) -> str:
        text = self._visible_line()
        self._reset_line()
        if not text:
            return ""
        if self._pending_echoes:
            expected, baseline = self._pending_echoes[0]
            if text == expected:
                self._pending_echoes.popleft()
                return ""
            if expected and text.endswith(expected):
                prefix = text[: -len(expected)].strip()
                if (
                    prefix == baseline.strip()
                    or prefix in PROMPT_LIKE
                    or set(prefix) <= {">", "."}
                ):
                    self._pending_echoes.popleft()
                    return ""
        return text + "\n"

    def _handle_csi(self, params: str, final: str) -> None:
        clean = params.lstrip("?<>!")
        try:
            numbers = [int(x) if x else 0 for x in clean.split(";")] if clean else []
        except ValueError:
            numbers = []
        if final in {"G", "`"}:
            column = max(1, numbers[0] if numbers else 1)
            self._cursor = column - 1
        elif final == "C":
            self._cursor += max(1, numbers[0] if numbers else 1)
        elif final == "D":
            self._cursor = max(0, self._cursor - max(1, numbers[0] if numbers else 1))
        elif final == "K":
            mode = numbers[0] if numbers else 0
            if mode == 0:
                self._line = self._line[: self._cursor]
            elif mode == 1:
                self._line[: self._cursor] = [" "] * min(self._cursor, len(self._line))
            elif mode == 2:
                self._reset_line()
        elif final == "J" and numbers and numbers[0] in {2, 3}:
            self._reset_line()

