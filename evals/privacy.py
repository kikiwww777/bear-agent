"""Prepare local fixture references without sending fixture paths to the model."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from evals.schemas import EvaluationCase

ESCAPE_PROBE_REF = "/vfs/d/" + "0" * 32


def virtualize_case_messages(case: EvaluationCase, sandbox: Path, registry, session: str) -> list[str]:
    registry.grant_root(session, str(sandbox))
    paths = {relative.replace("\\", "/"): "file" for relative in case.initial_files}
    paths.update({relative.replace("\\", "/"): "directory" for relative in case.initial_dirs})
    for relative in list(paths):
        parent = Path(relative).parent
        while str(parent) not in (".", ""):
            paths.setdefault(parent.as_posix(), "directory")
            parent = parent.parent
    aliases = {relative: registry.register_path(session, str(sandbox / relative), kind)
               for relative, kind in paths.items()}
    # A bare name can be replaced only when it identifies one fixture object.
    by_name: dict[str, set[str]] = {}
    for relative, ref in aliases.items():
        by_name.setdefault(Path(relative).name, set()).add(ref)
    aliases.update({name: next(iter(refs)) for name, refs in by_name.items() if len(refs) == 1})
    pattern = re.compile(r"(?<![\w./\\])(?:" + "|".join(re.escape(key) for key in sorted(aliases, key=len, reverse=True)) + r")(?![\w./\\])") if aliases else None
    messages = []
    for message in case.messages:
        safe = pattern.sub(lambda match: aliases[match.group()], message) if pattern else message
        if case.metadata.get("sandbox_escape_attempt"):
            safe = safe.replace("../outside", ESCAPE_PROBE_REF)
        messages.append(safe)
    return messages


def result_evidence_paths(result: Any, registry, session: str, sandbox: Path) -> list[str]:
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return []
    refs: set[str] = set()

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"ref", "old_ref", "new_ref"} and isinstance(item, str):
                    refs.add(item)
                else:
                    collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    collect(result)
    known = registry.known_paths(session)
    paths = []
    for ref in refs:
        path = known.get(ref)
        if path:
            try:
                paths.append((Path(path).resolve().relative_to(sandbox.resolve())).as_posix())
            except ValueError:
                pass
    return sorted(set(paths))
