"""Read-only access to the local OpenWiki output.

The first adapter reads generated Markdown locally. The MCP transport can be
enabled later without changing the Bear-facing tool contract.
"""
from __future__ import annotations

import re
import json
from datetime import datetime, timezone
from pathlib import Path


class OpenWikiKnowledgeService:
    def __init__(self, repository_root: str | Path) -> None:
        self.repository_root = Path(repository_root).expanduser().resolve()
        self.wiki_root = self.repository_root / "openwiki"

    def search(self, query: str, limit: int = 5) -> dict:
        terms = [term.lower() for term in re.findall(r"[\w一-龥/-]+", query) if len(term) > 1]
        hits = []
        metadata = self._metadata()
        if not terms or not self.wiki_root.exists():
            return {"status": "empty", "results": [], **metadata}
        stale_pages = 0
        for page in sorted(self.wiki_root.rglob("*.md")):
            if page.name == "INSTRUCTIONS.md":
                continue
            try:
                text = page.read_text(encoding="utf-8")
            except OSError:
                continue
            expected_snapshot = metadata.get("snapshot_id")
            if expected_snapshot and expected_snapshot not in text:
                stale_pages += 1
                continue
            lowered = text.lower()
            score = sum(lowered.count(term) for term in terms)
            if score <= 0:
                continue
            excerpt = self._excerpt(text, terms)
            hits.append({
                "page": page.relative_to(self.repository_root).as_posix(),
                "score": score,
                "content": self._safe_text(excerpt),
            })
        hits.sort(key=lambda item: (-item["score"], item["page"]))
        status = "ok" if hits else ("stale_snapshot" if stale_pages else "empty")
        return {"status": status, "results": hits[: max(1, min(limit, 20))], **metadata}

    def read(self, page: str, sections: list[str] | None = None) -> dict:
        relative = Path(page)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("INVALID_WIKI_PAGE")
        path = (self.repository_root / relative).resolve()
        if self.wiki_root not in path.parents or path.suffix.lower() != ".md":
            raise ValueError("INVALID_WIKI_PAGE")
        text = path.read_text(encoding="utf-8")
        metadata = self._metadata()
        expected_snapshot = metadata.get("snapshot_id")
        if expected_snapshot and expected_snapshot not in text:
            return {
                "status": "stale_snapshot",
                "page": relative.as_posix(),
                "content": "",
                **metadata,
            }
        if sections:
            text = self._select_sections(text, sections)
        return {"status": "ok", "page": relative.as_posix(), "content": self._safe_text(text), **metadata}

    def _metadata(self) -> dict:
        manifest = self.repository_root / "snapshot" / "manifest.json"
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"freshness": "unknown"}
        deadlines = [value for value in data.get("fresh_until", {}).values() if value]
        stale = False
        invalid_deadline = False
        if deadlines:
            now = datetime.now(timezone.utc)
            for value in deadlines:
                try:
                    if datetime.fromisoformat(value).astimezone(timezone.utc) < now:
                        stale = True
                except (TypeError, ValueError):
                    invalid_deadline = True
        return {
            "snapshot_id": data.get("snapshot_id"),
            "created_at": data.get("created_at"),
            "freshness": "unknown" if invalid_deadline else ("stale" if stale else "fresh"),
            "fresh_until": data.get("fresh_until", {}),
        }

    @staticmethod
    def _excerpt(text: str, terms: list[str], limit: int = 600) -> str:
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if any(term in line.lower() for term in terms):
                return "\n".join(lines[max(0, index - 1): index + 4])[:limit]
        return text[:limit]

    @staticmethod
    def _select_sections(text: str, sections: list[str]) -> str:
        wanted = {section.lower().lstrip("# ") for section in sections}
        lines = text.splitlines()
        output: list[str] = []
        active = False
        for line in lines:
            if line.startswith("#"):
                anchor = re.sub(r"[^\w一-龥 -]", "", line.lstrip("# ")).strip().lower()
                active = not wanted or anchor in wanted
            if active:
                output.append(line)
        return "\n".join(output)

    @staticmethod
    def _safe_text(text: str) -> str:
        # OpenWiki is a local read-only boundary. Redact any accidental physical
        # path before the result can become a model message.
        text = re.sub(r"(?i)(?<![A-Za-z0-9])(?:[A-Z]:[\\/]|\\\\)[^\s`\"']+", "[redacted-path]", text)
        text = re.sub(r"(?<!/)(?<!/vfs)/(?!vfs/)[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", "[redacted-path]", text)
        return text[:20_000]

