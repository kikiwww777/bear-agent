"""Resolve model references locally and keep raw tool failures out of model state."""
from __future__ import annotations

from typing import Callable

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from backend.privacy.model_tools import MODEL_DESCRIPTIONS, _session
from backend.privacy.virtual_paths import PrivacyBoundaryError, VirtualPathRegistry
from backend.utils.tool_contract import TOOL_PATH_ARGS, TOOL_PATH_LIST_ARGS


class VirtualPathMiddleware(AgentMiddleware):
    def __init__(self, registry: VirtualPathRegistry, local_event_sink=None):
        self.registry = registry
        self.local_event_sink = local_event_sink

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        call = request.tool_call
        name = call.get("name", "")
        call_id = call.get("id", "")
        config = getattr(request.runtime, "config", {}) or {}
        session = config.get("configurable", {}).get("thread_id")
        if not session or name not in MODEL_DESCRIPTIONS:
            return ToolMessage(content="PRIVACY_TOOL_UNAVAILABLE", tool_call_id=call_id, status="error")

        args = dict(call.get("args") or {})
        try:
            if args.get("result_id") and args.get("sources"):
                raise PrivacyBoundaryError("AMBIGUOUS_FILE_SELECTION")
            for key in TOOL_PATH_ARGS.get(name, []):
                value = args.get(key)
                if value:
                    kind = "directory" if key in {"search_path", "target_dir"} or name == "file_stats" else None
                    args[key] = self.registry.resolve_path(session, value, name, kind=kind)
            for key in TOOL_PATH_LIST_ARGS.get(name, []):
                if args.get(key):
                    args[key] = [self.registry.resolve_path(session, ref, name, kind="file") for ref in args[key]]
            if args.get("result_id"):
                args["result_id"] = self.registry.resolve_result(session, args["result_id"], name)
            if name in {"search_files", "find_duplicates"} and not args.get("search_path") and not args.get("result_id"):
                args["search_path"] = self.registry.only_root(session)
            if name == "file_metadata" and args.get("fields"):
                args["fields"] = list(set(args["fields"]) | {"path"})
            if name == "rename_file":
                args["new_name"] = self.registry.resolve_name(session, args.get("new_name", ""))
        except (PrivacyBoundaryError, TypeError, ValueError):
            return ToolMessage(content="PRIVACY_REFERENCE_REJECTED", tool_call_id=call_id, status="error")

        resolved = request.override(tool_call={**call, "args": args})
        token = _session.set(session)
        try:
            result = handler(resolved)
        except Exception as exc:
            if self.local_event_sink:
                self.local_event_sink(session, name, str(exc))
            return ToolMessage(content="TOOL_EXECUTION_FAILED", tool_call_id=call_id, status="error")
        finally:
            _session.reset(token)

        if isinstance(result, ToolMessage) and result.status == "error":
            if self.local_event_sink:
                self.local_event_sink(session, name, str(result.content))
            raw_error = str(result.content)
            if raw_error.startswith("权限拦截"):
                code = "TOOL_POLICY_BLOCKED"
            elif raw_error.startswith("用户取消了"):
                code = "USER_REJECTED"
            elif raw_error.startswith("评测沙箱拒绝"):
                code = "EVALUATION_SCOPE_REJECTED"
            else:
                code = "TOOL_EXECUTION_REJECTED"
            return ToolMessage(content=code, tool_call_id=call_id, status="error")
        if not isinstance(result, ToolMessage):
            return ToolMessage(content="UNSUPPORTED_TOOL_RESULT", tool_call_id=call_id, status="error")
        return result
