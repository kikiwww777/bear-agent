"""Orchestrate a local snapshot refresh and optional OpenWiki compilation."""
from __future__ import annotations

from pathlib import Path

from backend.services.computer_snapshot import ComputerSnapshotCollector, roots_from_environment
from backend.services.computer_state_repository import ComputerStateRepository
from backend.services.openwiki_runner import OpenWikiRunner


def refresh_computer_knowledge(*, roots: list[str] | None = None, state_root: str | Path | None = None, compile_wiki: bool = False) -> dict:
    """Write a sanitized snapshot and optionally run OpenWiki explicitly."""
    repository = ComputerStateRepository(state_root)
    snapshot = ComputerSnapshotCollector(roots if roots is not None else roots_from_environment()).collect()
    files = repository.write_snapshot(snapshot)
    result = {"status": "snapshot_written", "snapshot_id": snapshot.snapshot_id, "state_root": str(repository.root), "files": files}
    if compile_wiki:
        result["openwiki"] = OpenWikiRunner(repository.root).update(initialize=not (repository.wiki_dir / "index.md").exists())
    return result

