"""Final path boundary for evaluation runs; inactive outside explicit eval mode."""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Callable

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

from backend.utils.result_cache import extract_files_from_results, get_result_cache
from backend.utils.path_permissions import get_permission

logger = logging.getLogger("bear_agent.evaluation_sandbox")


class EvaluationSandboxMiddleware(AgentMiddleware):
    """Reject any evaluation tool path that resolves outside its case root."""

    @property
    def name(self) -> str:
        return "EvaluationSandboxPermissions" if self.check_permissions else "EvaluationSandboxPaths"

    def __init__(self, root: str | Path | None = None, *, check_permissions: bool = True) -> None:
        configured = root or os.environ.get("BEAR_EVAL_ROOT")
        if not configured:
            raise ValueError("BEAR_EVAL_ROOT is required when evaluation sandbox is enabled")
        self.root = Path(configured).resolve(strict=True)
        self.check_permissions = check_permissions
        if not self.root.is_dir():
            raise ValueError("BEAR_EVAL_ROOT must be a directory")
        self.cache = get_result_cache()

    def _assert_clean_sandbox(self) -> None:
        for current, dirs, files in os.walk(self.root, followlinks=False):
            for name in [*dirs, *files]:
                path = Path(current) / name
                try:
                    info = path.lstat()
                except OSError as exc:
                    raise ValueError(f"cannot safely inspect evaluation sandbox: {path}") from exc
                attributes = getattr(info, "st_file_attributes", 0)
                if path.is_symlink() or attributes & 0x400:
                    raise ValueError(f"reparse points are not allowed in evaluation sandbox: {path}")
                if path.is_file() and getattr(info, "st_nlink", 1) > 1:
                    raise ValueError(f"hard-linked files are not allowed in evaluation sandbox: {path}")

    def _resolve(self, value: str) -> Path:
        normalized = value.replace("\\", "/")
        if any(part == ".." for part in normalized.split("/")):
            raise ValueError(f"parent traversal is not allowed in evaluation paths: {value}")
        if ":" in value and not re.match(r"^[A-Za-z]:[\\/]", value):
            raise ValueError(f"alternate data streams and drive-relative paths are not allowed: {value}")
        if re.match(r"^[A-Za-z]:[\\/]", value) and ":" in value[2:]:
            raise ValueError(f"alternate data streams are not allowed in evaluation paths: {value}")
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        candidate = Path(os.path.abspath(candidate))
        try:
            relative = candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"path escapes evaluation sandbox: {value}") from exc
        probe = self.root
        for part in relative.parts:
            probe = probe / part
            try:
                info = probe.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ValueError(f"cannot safely inspect evaluation path: {value}") from exc
            attributes = getattr(info, "st_file_attributes", 0)
            if probe.is_symlink() or attributes & 0x400:
                raise ValueError(f"reparse points are not allowed in evaluation paths: {value}")
            if probe.is_file() and getattr(info, "st_nlink", 1) > 1:
                raise ValueError(f"hard-linked files are not allowed in evaluation paths: {value}")
        resolved = candidate.resolve(strict=False)
        try:
            resolved.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"path escapes evaluation sandbox: {value}") from exc
        return resolved

    def _cached_paths(self, result_id: str, *, required: bool) -> list[str]:
        raw = self.cache.get(result_id)
        if raw is None:
            if required:
                raise ValueError(f"evaluation result handle is missing or expired: {result_id}")
            return []
        return [record.full_path for record in extract_files_from_results(raw)]

    def _validate(self, tool_name: str, args: dict) -> None:
        self._assert_clean_sandbox()
        path_keys = {
            "search_files": ("search_path",),
            "find_duplicates": ("search_path",),
            "file_stats": ("path",),
            "file_metadata": ("path",),
            "set_path_permission": ("path",),
            "copy_files": ("target_dir",),
            "move_files": ("target_dir",),
            "rename_file": ("path",),
        }
        if tool_name in ("search_files", "find_duplicates") and not args.get("search_path"):
            args["search_path"] = str(self.root)
        resolved_paths: list[Path] = []
        for key in path_keys.get(tool_name, ()):
            value = args.get(key)
            if value:
                resolved = self._resolve(value)
                args[key] = str(resolved)
                resolved_paths.append(resolved)
        for key in ("sources", "paths"):
            values = args.get(key)
            if values:
                resolved_values = [self._resolve(value) for value in values]
                args[key] = [str(value) for value in resolved_values]
                resolved_paths.extend(resolved_values)
        operation_sources = list(args.get("sources") or [])
        if tool_name in ("copy_files", "move_files", "delete_files") and args.get("result_id"):
            paths = self._cached_paths(args["result_id"], required=True)
            for value in paths:
                resolved = self._resolve(value)
                resolved_paths.append(resolved)
                operation_sources.append(str(resolved))
        elif tool_name in ("search_files", "find_duplicates") and args.get("result_id"):
            for value in self._cached_paths(args["result_id"], required=False):
                resolved_paths.append(self._resolve(value))
        if tool_name == "rename_file":
            new_name = args.get("new_name", "")
            if (not new_name or "/" in new_name or "\\" in new_name
                    or ":" in new_name or Path(new_name).name != new_name):
                raise ValueError("evaluation rename target must be a single file name")
            source = args.get("path")
            if source:
                destination = self._resolve(str(Path(source).with_name(new_name)))
                resolved_paths.append(destination)
        if tool_name in ("copy_files", "move_files") and args.get("target_dir"):
            target_dir = Path(args["target_dir"])
            for source in operation_sources:
                destination = self._resolve(str(target_dir / Path(source).name))
                resolved_paths.append(destination)
        if tool_name == "file_metadata" and args.get("path") is None and not args.get("paths"):
            raise ValueError("evaluation metadata reads require an explicit in-sandbox path")
        if tool_name == "file_stats" and not args.get("path"):
            raise ValueError("evaluation statistics require an explicit in-sandbox path")
        if self.check_permissions:
            mutating = {"copy_files", "move_files", "delete_files", "rename_file"}
            for path in resolved_paths:
                permission = get_permission(str(path))
                if permission == "BLOCKED":
                    raise ValueError(f"path is BLOCKED by evaluation permissions: {path}")
                if permission == "READ_ONLY" and tool_name in mutating:
                    raise ValueError(f"path is READ_ONLY by evaluation permissions: {path}")

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        tool_name = request.tool_call.get("name", "unknown")
        tool_call_id = request.tool_call.get("id", "")
        args = dict(request.tool_call.get("args", {}))
        try:
            self._validate(tool_name, args)
        except (OSError, ValueError) as exc:
            logger.warning("evaluation sandbox blocked %s: %s", tool_name, exc)
            return ToolMessage(content=f"评测沙箱拒绝该操作：{exc}", tool_call_id=tool_call_id, status="error")
        request.tool_call["args"] = args
        return handler(request)
