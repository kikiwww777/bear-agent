"""Render model-visible references as real paths only in the local UI."""
from __future__ import annotations

from backend.privacy.virtual_paths import VIRTUAL_PATH, VirtualPathRegistry


class LocalDisplayRenderer:
    def __init__(self, registry: VirtualPathRegistry):
        self.registry = registry

    def render(self, session: str, text: str) -> str:
        known = self.registry.known_paths(session)
        rendered = VIRTUAL_PATH.sub(lambda match: known.get(match.group(), match.group()), text)
        for ref, name in self.registry.known_names(session).items():
            rendered = rendered.replace(ref, name)
        return rendered
