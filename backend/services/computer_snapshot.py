"""Collect a bounded, local-only summary of the current computer."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from backend.models.computer_snapshot import ComputerSnapshot, SnapshotSection, utc_now


class ComputerSnapshotCollector:
    """Collects computer facts without reading file contents.

    Roots are explicit. An empty root list means no directory scan, which keeps
    a first run from silently inspecting a user's home directory.
    """

    def __init__(
        self,
        roots: Iterable[str] = (),
        *,
        max_depth: int = 3,
        max_entries: int = 2000,
        collector_version: str = "bear-agent-computer-snapshot-v1",
    ) -> None:
        self.roots = [str(Path(root).expanduser()) for root in roots if root]
        self.max_depth = max(0, max_depth)
        self.max_entries = max(1, max_entries)
        self.collector_version = collector_version

    def collect(self) -> ComputerSnapshot:
        snapshot = ComputerSnapshot(
            snapshot_id=str(uuid.uuid4()),
            collector_version=self.collector_version,
        )
        snapshot.authorized_roots = self._virtual_roots(self.roots)
        snapshot.sections["machine"] = self._section(
            self._machine(), hours=24
        )
        snapshot.sections["storage"] = self._section(
            self._storage(), hours=1
        )
        snapshot.sections["folders"] = self._section(
            self._folders(), hours=1
        )
        snapshot.sections["software"] = self._section(
            self._software(), hours=24
        )
        snapshot.sections["security"] = self._section(
            {
                "authorized_roots": snapshot.authorized_roots,
                "default_policy": "realtime_confirmation_required_for_mutations",
            },
            hours=24,
        )
        return snapshot

    @staticmethod
    def _section(data: dict, *, hours: int) -> SnapshotSection:
        now = datetime.now(timezone.utc)
        return SnapshotSection(
            collected_at=now.replace(microsecond=0).isoformat(),
            fresh_until=(now + timedelta(hours=hours)).replace(microsecond=0).isoformat(),
            data=data,
        )

    def _machine(self) -> dict:
        return {
            "os": platform.system(),
            "os_release": platform.release(),
            "os_version": platform.version(),
            "architecture": platform.machine(),
            "cpu_count": os.cpu_count() or 0,
            "python": platform.python_version(),
            "timezone": datetime.now().astimezone().tzname(),
            "bear_agent": "local",
        }

    def _storage(self) -> dict:
        mounts: list[dict] = []
        candidates = self._drive_candidates()
        for root in candidates:
            try:
                usage = shutil.disk_usage(root)
            except OSError:
                continue
            mounts.append(
                {
                    "virtual_root": self._virtual_root(root),
                    "filesystem_root": self._filesystem_kind(root),
                    "total_bytes": usage.total,
                    "used_bytes": usage.used,
                    "free_bytes": usage.free,
                    "is_system": self._is_system_root(root),
                }
            )
        return {"drives": mounts}

    def _folders(self) -> dict:
        summaries = []
        for root in self.roots:
            summary = self._summarize_root(root)
            if summary is not None:
                summaries.append(summary)
        return {"roots": summaries}

    def _software(self) -> dict:
        everything = {"available": False, "sdk_loaded": False}
        if os.name == "nt":
            try:
                from backend.services.everything_client import EverythingClient

                client = EverythingClient()
                everything["sdk_loaded"] = True
                everything["available"] = bool(client.is_available())
            except Exception:
                # A health probe must never make the snapshot fail.
                pass
        return {
            "everything": everything,
            "search_engines": ["everything", "walk_fallback"],
            "bear_tools": [
                "search_files",
                "file_stats",
                "find_duplicates",
                "file_metadata",
                "copy_files",
                "move_files",
                "rename_file",
                "delete_files",
            ],
        }

    def _summarize_root(self, root: str) -> dict | None:
        path = Path(root).expanduser()
        if not path.exists() or not path.is_dir():
            return {
                "virtual_root": self._virtual_root(root),
                "status": "unavailable",
                "reason": "root_missing_or_not_directory",
            }
        queue: list[tuple[Path, int]] = [(path, 0)]
        files = dirs = total_size = visited = 0
        extensions: dict[str, int] = {}
        truncated = False
        while queue:
            current, depth = queue.pop(0)
            try:
                entries = list(current.iterdir())
            except (OSError, PermissionError):
                truncated = True
                continue
            for entry in entries:
                visited += 1
                if visited > self.max_entries:
                    truncated = True
                    queue.clear()
                    break
                try:
                    if entry.is_dir() and depth < self.max_depth:
                        dirs += 1
                        queue.append((entry, depth + 1))
                    elif entry.is_file():
                        files += 1
                        size = entry.stat().st_size
                        total_size += size
                        ext = entry.suffix.lower().lstrip(".") or "no_extension"
                        extensions[ext] = extensions.get(ext, 0) + 1
                except (OSError, PermissionError):
                    truncated = True
        return {
            "virtual_root": self._virtual_root(root),
            "depth": self.max_depth,
            "file_count": files,
            "directory_count": dirs,
            "total_size": total_size,
            "extensions": dict(sorted(extensions.items(), key=lambda item: (-item[1], item[0]))[:20]),
            "truncated": truncated,
        }

    def _drive_candidates(self) -> list[str]:
        if os.name == "nt":
            return [f"{chr(letter)}:\\" for letter in range(ord("A"), ord("Z") + 1) if Path(f"{chr(letter)}:\\").exists()]
        return ["/"]

    @staticmethod
    def _filesystem_kind(root: str) -> str:
        return "windows_volume" if os.name == "nt" else "posix_filesystem"

    @staticmethod
    def _is_system_root(root: str) -> bool:
        return (os.name == "nt" and root.upper().startswith("C:")) or root == "/"

    @staticmethod
    def _virtual_root(root: str) -> str:
        normalized = root.replace("\\", "/").rstrip("/")
        if len(normalized) == 2 and normalized[1] == ":":
            return f"/vfs/drive-{normalized[0].lower()}"
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
        return f"/vfs/root-{digest}"

    def _virtual_roots(self, roots: Iterable[str]) -> list[str]:
        return [self._virtual_root(root) for root in roots]


def roots_from_environment() -> list[str]:
    """Read explicit authorized roots without defaulting to a home scan."""
    raw = os.environ.get("BEAR_KNOWLEDGE_ROOTS", "")
    separator = ";" if os.name == "nt" else os.pathsep
    return [item.strip() for item in raw.split(separator) if item.strip()]

