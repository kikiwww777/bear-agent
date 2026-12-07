"""Redact and render computer snapshots before OpenWiki sees them."""
from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Any

from backend.models.computer_snapshot import ComputerSnapshot

SECRET_KEY = re.compile(r"(?i)(api[_-]?key|token|secret|password|private[_-]?key|credential)")
REAL_PATH = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:[A-Za-z]:[\\/])|(?:\\\\)|"
    r"(?<![:/A-Za-z0-9])/(?!vfs/)(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+)"
)


class SnapshotRedactor:
    """Converts a structured snapshot into safe JSON and Markdown."""

    def redact(self, snapshot: ComputerSnapshot) -> dict[str, Any]:
        result = deepcopy(snapshot.to_dict())
        result["redaction_profile"] = "computer-summary-v1"
        return self._clean(result)

    def render_markdown(self, snapshot: ComputerSnapshot) -> str:
        safe = self.redact(snapshot)
        lines = [
            "# Computer Snapshot",
            "",
            f"- Snapshot ID: `{safe['snapshot_id']}`",
            f"- Created: `{safe['created_at']}`",
            "- Physical paths are intentionally omitted; `/vfs/...` is a virtual path.",
            "",
        ]
        for name, section in safe.get("sections", {}).items():
            lines.extend([f"## {name}", "", "```json", json.dumps(section, ensure_ascii=False, indent=2), "```", ""])
        return "\n".join(lines)

    def _clean(self, value: Any) -> Any:
        if isinstance(value, dict):
            clean: dict[str, Any] = {}
            for key, item in value.items():
                if SECRET_KEY.search(str(key)):
                    continue
                clean[key] = self._clean(item)
            return clean
        if isinstance(value, list):
            return [self._clean(item) for item in value]
        if isinstance(value, str):
            if REAL_PATH.search(value) and not value.startswith("/vfs/"):
                return "[redacted-path]"
            return value
        return value

