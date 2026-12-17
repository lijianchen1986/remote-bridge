from __future__ import annotations

import os
import subprocess
import sys
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from pathlib import Path


def build_terminal_environment(source: dict[str, str] | None = None) -> dict[str, str]:
    """Return an interactive PTY environment, not the host agent's dumb TERM.

    Services launched by editors or automation commonly inherit TERM=dumb.
    Passing that value to ConPTY makes interactive tools such as Codex warn
    that the terminal is not interactive. The browser renderer still handles
    only line-oriented output; this environment describes the backend PTY.
    """
    environment = dict(os.environ if source is None else source)
    environment["TERM"] = "xterm-256color"
    environment["COLORTERM"] = "truecolor"
    environment.pop("NO_COLOR", None)
    return environment


class TerminalProcess(ABC):
    @property
    @abstractmethod
    def pid(self) -> int | None: ...

    @abstractmethod
    def read(self, size: int = 4096) -> str | bytes: ...

    @abstractmethod
    def write(self, data: str) -> None: ...

    @abstractmethod
    def resize(self, cols: int, rows: int) -> None: ...

    @abstractmethod
    def is_alive(self) -> bool: ...

    @abstractmethod
    def terminate_tree(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...


class WinPtyTerminal(TerminalProcess):
    """Windows ConPTY process supplied by pywinpty."""

    def __init__(
        self,
        argv: Sequence[str],
        cwd: Path,
        cols: int,
        rows: int,
    ) -> None:
        if sys.platform != "win32":
            raise RuntimeError("WinPtyTerminal can only run on Windows")
        # Imported lazily so static tools and non-Windows unit tests can load
        # the rest of the application.
        from winpty import PtyProcess

        environment = build_terminal_environment()
        environment["POWERSHELL_TELEMETRY_OPTOUT"] = "1"
        environment["POWERSHELL_UPDATECHECK"] = "Off"
        self._process = PtyProcess.spawn(
            list(argv),
            cwd=str(cwd),
            env=environment,
            dimensions=(rows, cols),
        )

    @property
    def pid(self) -> int | None:
        value = getattr(self._process, "pid", None)
        return int(value) if value is not None else None

    def read(self, size: int = 4096) -> str | bytes:
        return self._process.read(size)

    def write(self, data: str) -> None:
        self._process.write(data)

    def resize(self, cols: int, rows: int) -> None:
        self._process.setwinsize(rows, cols)

    def is_alive(self) -> bool:
        try:
            return bool(self._process.isalive())
        except Exception:
            return False

    def terminate_tree(self) -> None:
        pid = self.pid
        if pid is not None:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                subprocess.run(
                    ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                    check=False,
                    capture_output=True,
                    timeout=8,
                    creationflags=creation_flags,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            if self._process.isalive():
                self._process.terminate(force=True)
        except Exception:
            pass

    def close(self) -> None:
        try:
            self._process.close()
        except Exception:
            pass


TerminalFactory = Callable[[tuple[str, ...], Path, int, int], TerminalProcess]


def create_windows_terminal(
    argv: tuple[str, ...], cwd: Path, cols: int, rows: int
) -> TerminalProcess:
    return WinPtyTerminal(argv, cwd, cols, rows)

