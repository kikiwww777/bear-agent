"""Shared policy metadata for every tool exposed by Bear Agent."""

TOOL_PATH_ARGS: dict[str, list[str]] = {
    'history_overview': [], 'search_history': [],
    'list_history': [], 'get_operation_detail': [], 'get_restore_preview': [],
    "update_computer_knowledge": [], "search_computer_knowledge": [], "read_computer_knowledge": [],
    "run_bash": [],
    "search_files": ["search_path"],
    "file_stats": ["path"],
    "find_duplicates": ["search_path"],
    "file_metadata": ["path"],
    "set_path_permission": ["path"],
    "copy_files": ["target_dir"],
    "move_files": ["target_dir"],
    "rename_file": ["path"],
    "delete_files": [],
    "write_todos": [],
}

TOOL_PATH_LIST_ARGS: dict[str, list[str]] = {
    "file_metadata": ["paths"],
    "delete_files": ["sources"],
    "copy_files": ["sources"],
    "move_files": ["sources"],
}

TOOL_RISK_LEVEL: dict[str, str] = {
    'history_overview': 'SAFE', 'search_history': 'SAFE',
    'list_history': 'SAFE', 'get_operation_detail': 'SAFE', 'get_restore_preview': 'SAFE',
    "update_computer_knowledge": "LOW", "search_computer_knowledge": "SAFE", "read_computer_knowledge": "SAFE",
    "run_bash": "CRITICAL",
    "search_files": "SAFE",
    "file_stats": "SAFE",
    "find_duplicates": "SAFE",
    "file_metadata": "SAFE",
    "set_path_permission": "MEDIUM",  # Relaxation is raised to HIGH at confirmation time.
    "copy_files": "LOW",
    "move_files": "HIGH",
    "delete_files": "HIGH",
    "rename_file": "MEDIUM",
    "write_todos": "SAFE",
}


def validate_tool_contract(tools: list) -> None:
    """Fail startup if a new tool has no policy metadata."""
    registered = {tool.name for tool in tools}
    if not registered.issubset(TOOL_RISK_LEVEL) or not registered.issubset(TOOL_PATH_ARGS):
        raise ValueError("Tool policy registration does not match the agent tools")
