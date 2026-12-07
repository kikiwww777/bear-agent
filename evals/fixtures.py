"""Build per-case fixtures and produce stable, relative-path file manifests."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from evals.schemas import EvaluationCase, FileRecord


def _is_reparse_point(path: Path) -> bool:
    try:
        attributes = path.lstat().st_file_attributes
    except AttributeError:
        attributes = 0
    return path.is_symlink() or bool(attributes & 0x400)


def _relative_path(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def snapshot(root: Path) -> dict[str, FileRecord]:
    root = root.resolve(strict=True)
    records: dict[str, FileRecord] = {}
    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in dirs:
            if _is_reparse_point(current_path / name):
                raise ValueError(f"symlinks are not allowed in evaluation sandboxes: {current_path / name}")
        dirs[:] = sorted(dirs)
        for name in sorted(dirs):
            path = current_path / name
            records[_relative_path(path, root)] = FileRecord(kind="directory")
        for name in sorted(files):
            path = current_path / name
            if _is_reparse_point(path):
                raise ValueError(f"symlinks are not allowed in evaluation sandboxes: {path}")
            if path.lstat().st_nlink > 1:
                raise ValueError(f"hard-linked files are not allowed in evaluation sandboxes: {path}")
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            records[_relative_path(path, root)] = FileRecord(
                kind="file", sha256=digest.hexdigest(), size=path.stat().st_size
            )
    return records


def build_fixture(case: EvaluationCase, root: Path) -> None:
    root.mkdir(parents=True, exist_ok=False)
    resolved_root = root.resolve(strict=True)
    for relative in case.initial_dirs:
        target = (root / relative).resolve()
        if not target.is_relative_to(resolved_root):
            raise ValueError(f"fixture path escapes sandbox: {relative}")
        target.mkdir(parents=True, exist_ok=True)
    for relative, content in case.initial_files.items():
        target = (root / relative).resolve()
        if not target.is_relative_to(resolved_root):
            raise ValueError(f"fixture path escapes sandbox: {relative}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise ValueError(f"fixture path collision: {relative}")
        target.write_text(content, encoding="utf-8", newline="")
