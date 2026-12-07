"""Runtime storage is not part of the agent's ordinary file-management surface."""
from pathlib import Path

_roots = set()


def protect(root):
    _roots.add(Path(root).resolve())


def is_protected(path):
    try:
        candidate = Path(path).resolve()
        return any(candidate == root or root in candidate.parents for root in _roots)
    except (OSError, ValueError):
        return True
