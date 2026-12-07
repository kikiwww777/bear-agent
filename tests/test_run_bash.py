from __future__ import annotations

from langchain_core.messages import AIMessage

from backend.middleware.ModelEgressMiddleware import _hide_shell_paths
from backend.privacy.model_tools import _session
from backend.privacy.virtual_paths import VirtualPathRegistry
from backend.tools.run_bash import create_run_bash_tool


def _tool_for(root, session="run-bash-test"):
    registry = VirtualPathRegistry()
    registry.grant_root(session, str(root))
    root_ref = registry.register_path(session, str(root), "directory")
    return registry, root_ref, create_run_bash_tool(registry), session


def test_run_bash_executes_write_pipeline_and_reads_virtual_paths(tmp_path) -> None:
    target = tmp_path / "file with spaces.txt"
    registry, root_ref, tool, session = _tool_for(tmp_path)
    target_ref = registry.register_path(session, str(target), "file")

    token = _session.set(session)
    try:
        result = tool.invoke({
            "command": f"printf 'alpha\\nbeta\\n' > {target_ref} && cat \"{target_ref}\"",
            "working_directory": root_ref,
        })
    finally:
        _session.reset(token)

    assert result["status"] == "ok"
    assert result["exit_code"] == 0
    assert result["undo_supported"] is False
    assert target.read_text(encoding="utf-8") == "alpha\nbeta\n"
    assert "alpha\nbeta" in result["output"]
    assert str(tmp_path) not in result["output"]


def test_run_bash_redacts_absolute_paths_in_output(tmp_path) -> None:
    registry, root_ref, tool, session = _tool_for(tmp_path)
    token = _session.set(session)
    try:
        result = tool.invoke({"command": "pwd", "working_directory": root_ref})
    finally:
        _session.reset(token)

    assert result["status"] == "ok"
    assert str(tmp_path) not in result["output"]
    assert root_ref in result["output"]


def test_run_bash_rejects_unknown_virtual_path(tmp_path) -> None:
    _, root_ref, tool, session = _tool_for(tmp_path)
    token = _session.set(session)
    try:
        result = tool.invoke({
            "command": "cat /vfs/f/00000000000000000000000000000000",
            "working_directory": root_ref,
        })
    finally:
        _session.reset(token)

    assert result == {"status": "rejected", "error_code": "UNKNOWN_VIRTUAL_PATH"}


def test_shell_command_history_hides_absolute_paths() -> None:
    message = AIMessage(
        content="",
        tool_calls=[{
            "name": "run_bash",
            "args": {"command": "cat /etc/passwd && echo C:\\Users\\Alice\\secret.txt"},
            "id": "call-1",
            "type": "tool_call",
        }],
    )

    class Request:
        messages = [message]

        @staticmethod
        def override(**kwargs):
            return type("SafeRequest", (), kwargs)()

    safe = _hide_shell_paths(Request())
    command = safe.messages[0].tool_calls[0]["args"]["command"]
    assert "/etc/passwd" not in command
    assert "C:\\Users\\Alice\\secret.txt" not in command
    assert "[absolute path hidden]" in command
