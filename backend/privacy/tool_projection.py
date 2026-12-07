"""Explicit allowlist projections for results returned to the model."""
from __future__ import annotations

from typing import Any
from pathlib import Path

from backend.privacy.virtual_paths import VirtualPathRegistry


def _value(item: Any, key: str, default: Any = None) -> Any:
    return item.get(key, default) if isinstance(item, dict) else getattr(item, key, default)


def _file(registry: VirtualPathRegistry, session: str, item: Any) -> dict:
    path = _value(item, "full_path")
    kind = "directory" if Path(path).is_dir() else "file"
    ref = registry.register_path(session, path, kind)
    return {"ref": ref, "kind": kind, "size": _value(item, "size", 0)}


def project_tool_result(
    registry: VirtualPathRegistry, session: str, tool_name: str, result: Any,
) -> dict:
    """Build model-visible output without serializing raw tool objects first."""
    if tool_name == "search_files":
        internal = _value(result, "result_id")
        ref = registry.result_ref(session, internal) if _value(result, "results") is not None else registry.register_result(session, internal, "search")
        records = _value(result, "preview")
        if records is None:
            records = _value(result, "results", [])
        return {
            "result_id": ref,
            "total_files": _value(result, "total_files", 0),
            "files": [_file(registry, session, item) for item in records],
            "has_more": _value(result, "has_more", False),
            "page": _value(result, "page", 1),
        }

    if tool_name == "find_duplicates":
        internal = _value(result, "result_id")
        if internal:
            ref = registry.result_ref(session, internal) if _value(result, "results") is not None else registry.register_result(session, internal, "duplicates")
        else:
            ref = None
        groups = _value(result, "preview")
        if groups is None:
            groups = _value(result, "results", [])
        return {
            "result_id": ref,
            "total_groups": _value(result, "total_groups", 0),
            "total_wasted": _value(result, "total_wasted", 0),
            "groups": [{
                "count": _value(group, "count", 0),
                "size": _value(group, "size", 0),
                "wasted": _value(group, "wasted", 0),
                "files": [_file(registry, session, item) for item in _value(group, "files", [])],
            } for group in groups],
            "has_more": _value(result, "has_more", False),
            "page": _value(result, "page", 1),
        }

    if tool_name == "file_stats":
        return {
            "directory": registry.register_path(session, _value(result, "path"), "directory"),
            "file_count": _value(result, "file_count", 0),
            "dir_count": _value(result, "dir_count", 0),
            "total_size": _value(result, "total_size", 0),
            "truncated": _value(result, "truncated", False),
            "by_category": [{"category": _value(item, "category"), "count": _value(item, "count"), "total_size": _value(item, "total_size")}
                            for item in _value(result, "by_category", [])],
            "by_extension": [{"extension": _value(item, "extension"), "count": _value(item, "count"), "total_size": _value(item, "total_size")}
                           for item in _value(result, "by_extension", [])],
            "by_directory": [{"ref": registry.register_path(session, _value(item, "path"), "directory"),
                              "count": _value(item, "count"), "total_size": _value(item, "total_size")}
                             for item in _value(result, "by_directory", [])],
            "largest_files": [{"ref": registry.register_path(session, _value(item, "full_path"), "file"),
                               "size": _value(item, "size"), "category": _value(item, "category")}
                              for item in _value(result, "largest_files", [])],
        }

    if tool_name == "file_metadata":
        if isinstance(result, list):
            return {"items": [project_tool_result(registry, session, tool_name, item) for item in result]}
        path = _value(result, "path")
        if path is None:
            return {"status": "not_found"}
        safe = {"ref": registry.register_path(session, path, "file")}
        if _value(result, "error") is not None:
            safe["error_code"] = "METADATA_UNAVAILABLE"
        else:
            for field in ("extension", "size", "mime_type", "created", "modified"):
                value = _value(result, field)
                if value is not None:
                    safe[field] = value
        return safe

    if tool_name in {"copy_files", "move_files", "delete_files"}:
        failed = []
        for item in _value(result, "failed_files", []):
            path = _value(item, "source")
            failed.append({"ref": registry.register_path(session, path, "file"), "error_code": "OPERATION_FAILED"})
        return {
            "total_files": _value(result, "total_files", 0),
            "success_count": _value(result, "success_count", 0),
            "fail_count": _value(result, "fail_count", 0),
            "skipped_count": _value(result, "skipped_count", 0),
            "failed_files": failed,
        }

    if tool_name == "rename_file":
        old = _value(result, "old_path")
        new = _value(result, "new_path")
        kind = "directory" if new and Path(new).is_dir() else "file"
        return {
            "success": bool(_value(result, "success")),
            "old_ref": registry.register_path(session, old, kind) if old else None,
            "new_ref": registry.register_path(session, new, kind) if new else None,
            "error_code": "RENAME_FAILED" if not _value(result, "success") else None,
        }
    raise ValueError(f"No model projection for {tool_name}")
