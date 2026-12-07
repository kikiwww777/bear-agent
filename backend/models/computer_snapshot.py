"""Schemas for the local computer knowledge snapshot.

The snapshot is deliberately a small, JSON-serializable summary. It is not a
file inventory and must never contain credentials or physical paths in the
model-facing representation.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class SnapshotSection:
    status: str = "complete"
    collected_at: str = field(default_factory=utc_now)
    fresh_until: str | None = None
    reason: str | None = None
    truncated: bool = False
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class ComputerSnapshot:
    schema_version: int = 1
    snapshot_id: str = ""
    created_at: str = field(default_factory=utc_now)
    collector_version: str = "bear-agent"
    sections: dict[str, SnapshotSection] = field(default_factory=dict)
    authorized_roots: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "snapshot_id": self.snapshot_id,
            "created_at": self.created_at,
            "collector_version": self.collector_version,
            "authorized_roots": list(self.authorized_roots),
            "sections": {
                name: asdict(section) for name, section in self.sections.items()
            },
        }

