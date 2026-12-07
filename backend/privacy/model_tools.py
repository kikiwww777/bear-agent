"""Expose existing file tools through schemas that contain no physical paths."""
from __future__ import annotations

import json
from contextvars import ContextVar

from langchain_core.tools import StructuredTool
from pydantic import Field, create_model

from backend.privacy.tool_projection import project_tool_result
from backend.privacy.virtual_paths import VirtualPathRegistry

_session: ContextVar[str | None] = ContextVar("bear_privacy_session", default=None)

MODEL_DESCRIPTIONS = {
    'history_overview': 'Read a bounded list of recent operation identifiers.',
    'search_history': 'Search operation history without revealing physical paths.',
    'list_history': 'List local operation identifiers without physical paths.',
    'get_operation_detail': 'Read privacy-filtered operation details.',
    'get_restore_preview': 'Check restoration conflicts; execution requires local user confirmation.',
    "search_files": "Search within an authorized virtual directory. Return opaque file references and a batch result_id. Set page_size for the number shown per page. max_results caps the entire batch. Keep page_size unchanged when fetching the next page.",
    "find_duplicates": "Find duplicate files within an authorized virtual directory. Return groups of opaque file references.",
    "file_stats": "Summarize an authorized virtual directory without revealing physical paths or names.",
    "file_metadata": "Read safe metadata for one or more virtual file references.",
    "copy_files": "Copy sources identified by virtual references or a result_id into a virtual target directory.",
    "move_files": "Move sources identified by virtual references or a result_id into a virtual target directory.",
    "delete_files": "Delete virtual file references or a whole result set after local confirmation.",
    "rename_file": "Rename a virtual file using a locally registered new-name reference.",
    "search_computer_knowledge": "Search the local, sanitized OpenWiki computer summary. This never scans or changes files.",
    "read_computer_knowledge": "Read a selected section from the local, sanitized OpenWiki computer summary.",
    "update_computer_knowledge": "Maintain a user-provided note about an authorized object.",
    "run_bash": "Use as a last resort when Bear-specific tools cannot complete the task. Runs full Bash scripts, including file writes and program execution, under the current account's permissions. Every call requires local user confirmation and is not covered by Bear Undo. Use virtual paths or paths relative to the authorized working directory.",
}

_PRIVATE_FIELDS = {"path", "paths", "sources", "search_path", "target_dir", "result_id", "new_name"}


def _safe_schema(raw_tool):
    fields = {}
    for name, field in raw_tool.args_schema.model_fields.items():
        default = ... if field.is_required() else field.default
        description = "Use an existing virtual reference; never a physical path." if name in _PRIVATE_FIELDS else {"page_size":"Items per page", "max_results":"Total search cap across all pages"}.get(name, "Tool option.")
        fields[name] = (field.annotation, Field(default, description=description))
    return create_model(f"Private{raw_tool.name.title().replace('_', '')}Args", **fields)


def model_facing_tools(raw_tools: list, registry: VirtualPathRegistry, local_result_sink=None) -> list[StructuredTool]:
    tools = []
    for raw_tool in raw_tools:
        if raw_tool.name == "set_path_permission":
            continue
        if raw_tool.name not in MODEL_DESCRIPTIONS:
            raise ValueError(f"Missing private model tool contract: {raw_tool.name}")

        def execute(_raw=raw_tool, **kwargs):
            session = _session.get()
            if session is None:
                raise ValueError("PRIVACY_SESSION_REQUIRED")
            raw_result = _raw.invoke(kwargs)
            projected = project_tool_result(registry, session, _raw.name, raw_result)
            if local_result_sink is not None:
                local_result_sink(session, _raw.name, projected, raw_result)
            return json.dumps(projected, ensure_ascii=False)

        # Default-bound _raw is an implementation detail, not a model parameter.
        tools.append(StructuredTool.from_function(
            func=execute,
            name=raw_tool.name,
            description=MODEL_DESCRIPTIONS[raw_tool.name],
            args_schema=_safe_schema(raw_tool),
        ))
    return tools
