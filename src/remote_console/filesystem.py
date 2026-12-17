from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any


def list_directories(
    requested_path: str | None,
    default_cwd: Path,
    max_entries: int = 2000,
) -> dict[str, Any]:
    """List child folders for the authenticated Windows directory chooser."""
    raw = (requested_path or "").strip()
    target = default_cwd if not raw else Path(raw).expanduser()
    try:
        target = target.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("目录不存在或无法访问") from exc
    if not target.is_dir():
        raise ValueError("路径不是文件夹")
    try:
        with os.scandir(target) as entries:
            directories: list[dict[str, str]] = []
            truncated = False
            for entry in entries:
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                directories.append(
                    {
                        "name": entry.name,
                        "path": str(Path(entry.path).resolve(strict=False)),
                    }
                )
                if len(directories) >= max_entries:
                    truncated = True
                    break
    except OSError as exc:
        raise ValueError("没有权限读取这个目录") from exc
    directories.sort(key=lambda item: item["name"].casefold())
    drives: list[dict[str, str]] = []
    if sys.platform == "win32":
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            root = Path(f"{letter}:\\")
            try:
                if root.is_dir():
                    drives.append({"name": f"{letter}:", "path": str(root)})
            except OSError:
                continue
    parent = target.parent
    return {
        "path": str(target),
        "name": target.name or str(target),
        "parent": None if parent == target else str(parent),
        "drives": drives,
        "directories": directories,
        "truncated": truncated,
    }
