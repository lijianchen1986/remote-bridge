from __future__ import annotations

import sys
from pathlib import Path

import pytest

from remote_console.filesystem import list_directories


def test_windows_directory_listing_sorts_folders_and_files_are_excluded(
    tmp_path: Path,
) -> None:
    (tmp_path / "zeta").mkdir()
    (tmp_path / "Alpha").mkdir()
    (tmp_path / "readme.txt").write_text("not a directory", encoding="utf-8")
    listing = list_directories(str(tmp_path), tmp_path)
    assert [item["name"] for item in listing["directories"]] == ["Alpha", "zeta"]
    assert listing["path"] == str(tmp_path.resolve())
    assert listing["parent"] == str(tmp_path.resolve().parent)
    if sys.platform == "win32":
        assert listing["drives"]


def test_blank_path_opens_service_default_directory(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    listing = list_directories("", project)
    assert listing["path"] == str(project.resolve())


def test_file_and_missing_paths_are_rejected(tmp_path: Path) -> None:
    file = tmp_path / "file.txt"
    file.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        list_directories(str(file), tmp_path)
    with pytest.raises(ValueError):
        list_directories(str(tmp_path / "missing"), tmp_path)
