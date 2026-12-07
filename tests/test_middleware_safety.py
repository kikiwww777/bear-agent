"""Regression tests for policy, confirmation, and operation evidence."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from langchain_core.messages import ToolMessage

from backend.middleware.HumanConfirmMiddleware import HumanConfirmMiddleware, assess_risk
from backend.middleware.ObservabilityMiddleware import ObservabilityMiddleware
from backend.middleware.ToolPolicyMiddleware import ToolPolicyMiddleware
from backend.models import SearchResult
from backend.services.search_engines import ParsedSearch, WalkEngine
from backend.tools.set_path_permission import set_path_permission
from backend.utils import path_permissions
from backend.utils.result_cache import get_result_cache
from backend.utils.tool_contract import validate_tool_contract


def request(name: str, args: dict) -> SimpleNamespace:
    return SimpleNamespace(tool_call={"name": name, "args": args, "id": "call-1"})


def test_cached_target_is_checked_against_path_permissions(monkeypatch):
    cache = get_result_cache()
    cache.put("safety-handle", [SearchResult(
        name="secret.txt", path=r"D:\private", full_path=r"D:\private\secret.txt",
        size=1, modified="",
    )])
    monkeypatch.setattr(
        "backend.middleware.ToolPolicyMiddleware.get_permission",
        lambda path: "BLOCKED" if "private" in path else "ALLOW",
    )
    handler = MagicMock()
    try:
        result = ToolPolicyMiddleware().wrap_tool_call(
            request("delete_files", {"result_id": "safety-handle"}), handler
        )
        assert result.status == "error"
        assert "禁止访问" in result.content
        handler.assert_not_called()
    finally:
        cache.remove("safety-handle")


def test_permission_relaxation_requires_approval(monkeypatch):
    monkeypatch.setattr(
        "backend.middleware.HumanConfirmMiddleware.get_permission",
        lambda path: "READ_ONLY",
    )
    seen = []
    middleware = HumanConfirmMiddleware(
        confirmation_callback=lambda summary, context: seen.append(summary) or False,
    )
    handler = MagicMock()
    result = middleware.wrap_tool_call(
        request("set_path_permission", {"path": r"D:\protected", "permission": "ALLOW"}),
        handler,
    )
    assert result.status == "error"
    assert "原权限：READ_ONLY" in seen[0]
    assert "新权限：ALLOW" in seen[0]
    handler.assert_not_called()
    assert assess_risk("set_path_permission", {"path": r"D:\protected", "permission": "ALLOW"})[0] >= 3


def test_approval_is_cancelled_when_source_changes(tmp_path: Path):
    source = tmp_path / "source.txt"
    source.write_text("before")
    handler = MagicMock()

    def mutate_during_confirmation(summary, context):
        source.write_text("changed after approval prompt")
        return True

    middleware = HumanConfirmMiddleware(confirmation_callback=mutate_during_confirmation)
    result = middleware.wrap_tool_call(
        request("delete_files", {"sources": [str(source)], "to_recycle_bin": False}),
        handler,
    )
    assert result.status == "error"
    assert "已变化" in result.content
    handler.assert_not_called()


def test_tool_result_distinguishes_partial_and_failed_operations():
    result = lambda content: ToolMessage(content=content, tool_call_id="call-1")
    assert ObservabilityMiddleware._tool_result(result("total_files=2 success_count=1 fail_count=1"))[0] == "partial"
    assert ObservabilityMiddleware._tool_result(result("total_files=1 success_count=0 fail_count=1"))[0] == "error"
    assert ObservabilityMiddleware._tool_result(result("total_files=1 success_count=0 skipped_count=1"))[0] == "partial"
    assert ObservabilityMiddleware._tool_outcome("error", "用户取消了 delete_files 操作。") == "user_rejected"
    assert ObservabilityMiddleware._tool_outcome("error", "权限拦截：只读路径") == "policy_blocked"


def test_tool_registry_rejects_missing_policy():
    try:
        validate_tool_contract([SimpleNamespace(name="new_unregistered_tool")])
    except ValueError:
        pass
    else:
        raise AssertionError("unregistered tools must fail startup")


def test_permission_change_end_to_end_without_touching_user_config(tmp_path: Path):
    config = tmp_path / "permissions.json"
    try:
        with patch.object(path_permissions, "_CONFIG_FILE", config):
            path_permissions.load_permissions()
            path_permissions.save_permission(r"D:\protected", "READ_ONLY")
            tool_request = request("set_path_permission", {
                "path": r"D:\protected", "permission": "ALLOW",
            })

            def run(approved: bool) -> ToolMessage:
                confirmation = HumanConfirmMiddleware(
                    confirmation_callback=lambda summary, context: approved,
                )
                return ToolPolicyMiddleware().wrap_tool_call(
                    tool_request,
                    lambda checked: confirmation.wrap_tool_call(
                        checked,
                        lambda ready: ToolMessage(
                            content=set_path_permission.invoke(ready.tool_call["args"]),
                            tool_call_id="call-1",
                        ),
                    ),
                )

            assert run(False).status == "error"
            assert path_permissions.get_permission(r"D:\protected") == "READ_ONLY"
            assert run(True).status == "success"
            assert path_permissions.get_permission(r"D:\protected") == "ALLOW"
    finally:
        path_permissions.load_permissions()


def test_walk_search_skips_blocked_subtree(tmp_path: Path):
    allowed = tmp_path / "allowed.txt"
    allowed.write_text("visible")
    blocked = tmp_path / "private"
    blocked.mkdir()
    (blocked / "hidden.txt").write_text("hidden")
    with patch("backend.services.search_engines.get_permission", side_effect=lambda path: (
        "BLOCKED" if "private" in str(path) else "ALLOW"
    )):
        results = WalkEngine().search(ParsedSearch(search_path=str(tmp_path)))
    assert [item.name for item in results] == ["allowed.txt"]
