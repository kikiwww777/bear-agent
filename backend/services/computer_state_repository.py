"""Local repository and snapshot persistence for the computer knowledge base."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path

from backend.models.computer_snapshot import ComputerSnapshot
from backend.privacy.snapshot_redaction import SnapshotRedactor


class ComputerStateRepository:
    """Persist only sanitized computer state in a private local directory."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root or self.default_root()).expanduser().resolve()
        self.snapshot_dir = self.root / "snapshot"
        self.sanitized_dir = self.root / "sanitized"
        self.wiki_dir = self.root / "openwiki"
        self._redactor = SnapshotRedactor()

    @staticmethod
    def default_root() -> Path:
        if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
            return Path(os.environ["LOCALAPPDATA"]) / "Bear" / "computer-state"
        return Path.home() / ".bear" / "computer-state"

    def ensure_layout(self) -> None:
        for directory in (self.snapshot_dir, self.sanitized_dir, self.wiki_dir):
            directory.mkdir(parents=True, exist_ok=True)
        gitignore = self.root / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text(
                "snapshot/raw/\n*.secret\n.env\nnode_modules/\n", encoding="utf-8"
            )
        instructions = self.wiki_dir / "INSTRUCTIONS.md"
        if not instructions.exists():
            instructions.write_text(
                "# Computer Wiki Instructions\n\n"
                "Use only sanitized snapshots. Keep `/vfs/...` virtual paths. "
                "Every page must show source and freshness. Never include physical paths, secrets, or file contents.\n",
                encoding="utf-8",
            )
        # OpenWiki code mode expects a repository boundary. This repository is
        # private, local, and contains only sanitized state plus generated wiki.
        if not (self.root / ".git").exists():
            subprocess.run(
                ["git", "init", "--quiet"],
                cwd=self.root,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def write_snapshot(self, snapshot: ComputerSnapshot) -> dict[str, str]:
        self.ensure_layout()
        safe = self._redactor.redact(snapshot)
        files: dict[str, str] = {}
        for name, payload in {
            "machine.json": safe["sections"].get("machine", {}),
            "storage.json": safe["sections"].get("storage", {}),
            "folders.json": safe["sections"].get("folders", {}),
            "software.json": safe["sections"].get("software", {}),
            "security.json": safe["sections"].get("security", {}),
        }.items():
            files[name] = self._atomic_json(self.snapshot_dir / name, payload)
        manifest = {
            "schema_version": 1,
            "snapshot_id": safe["snapshot_id"],
            "created_at": safe["created_at"],
            "collector_version": safe["collector_version"],
            "authorized_roots": safe["authorized_roots"],
            "files": files,
            "redaction_profile": safe["redaction_profile"],
            "fresh_until": {
                name: section.get("fresh_until")
                for name, section in safe.get("sections", {}).items()
            },
        }
        self._atomic_json(self.snapshot_dir / "manifest.json", manifest)
        self._atomic_text(self.sanitized_dir / "latest-snapshot.md", self._redactor.render_markdown(snapshot))
        return files

    @staticmethod
    def _atomic_json(path: Path, payload: dict) -> str:
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ComputerStateRepository._atomic_text(path, text)
        return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()

    @staticmethod
    def _atomic_text(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            handle.write(text)
            temporary = Path(handle.name)
        temporary.replace(path)

