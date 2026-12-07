"""Fail closed before a model invocation when context contains physical paths."""
from __future__ import annotations

import re
from typing import Callable

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse

from backend.privacy.egress import ModelEgressGuard
from backend.privacy.model_tools import _session
from backend.privacy.virtual_paths import PrivacyBoundaryError


def _replace_names(value, names):
    if isinstance(value, str):
        for name, ref in names:
            value = re.sub(r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])", ref, value, flags=re.IGNORECASE)
        return value
    if isinstance(value, list):
        return [_replace_names(item, names) for item in value]
    if isinstance(value, dict):
        return {key: _replace_names(item, names) for key, item in value.items()}
    return value


def _virtualize_registered_names(request, registry, session):
    by_name = {}
    for ref, path in registry.known_paths(session).items():
        name = re.split(r"[\\/]", path.rstrip("\\/"))[-1]
        if len(name) >= 3:
            by_name.setdefault(name.casefold(), []).append((name, ref))
    names = sorted((values[0] for values in by_name.values() if len(values) == 1),
                   key=lambda pair: len(pair[0]), reverse=True)
    messages = []
    changed = False
    for message in request.messages:
        update = {}
        content = _replace_names(getattr(message, "content", None), names)
        if content != getattr(message, "content", None):
            update["content"] = content
        calls = getattr(message, "tool_calls", None)
        if calls:
            safe_calls = _replace_names(calls, names)
            if safe_calls != calls:
                update["tool_calls"] = safe_calls
        messages.append(message.model_copy(update=update) if update else message)
        changed = changed or bool(update)
    return request.override(messages=messages) if changed else request

_ABSOLUTE_PATH = re.compile(
    r"(?<![\w:/])(?:[A-Za-z]:[\\/][^\s\"'<>|;]+|"
    r"\\\\[^\\/\s]+[\\/][^\s\"'<>|;]+|"
    r"/(?!/|vfs/)[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)"
)


def _hide_shell_paths(request: ModelRequest) -> ModelRequest:
    """Keep physical paths from executed shell commands out of later LLM turns."""
    messages = []
    changed = False
    for message in request.messages:
        calls = getattr(message, "tool_calls", None)
        if not calls:
            messages.append(message)
            continue
        safe_calls = []
        for call in calls:
            if call.get("name") == "run_bash":
                args = dict(call.get("args") or {})
                command = args.get("command")
                if isinstance(command, str):
                    redacted = _ABSOLUTE_PATH.sub("[absolute path hidden]", command)
                    if redacted != command:
                        args["command"] = redacted
                        call = {**call, "args": args}
                        changed = True
            safe_calls.append(call)
        messages.append(message.model_copy(update={"tool_calls": safe_calls}) if safe_calls != calls else message)
    return request.override(messages=messages) if changed else request


class ModelEgressMiddleware(AgentMiddleware):
    def __init__(self, guard: ModelEgressGuard):
        self.guard = guard

    def wrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        session = _session.get()
        if session is None:
            raise PrivacyBoundaryError("PRIVACY_SESSION_REQUIRED")
        request = _virtualize_registered_names(request, self.guard.registry, session)
        request = _hide_shell_paths(request)
        payload = {
            "messages": [message.model_dump(mode="json") for message in request.messages],
            "system": request.system_message.model_dump(mode="json") if request.system_message else None,
            "tools": [{"name": tool.name, "description": tool.description, "args": tool.args}
                      for tool in request.tools if hasattr(tool, "name")],
        }
        self.guard.check(session, payload)
        try:
            return handler(request)
        except Exception as exc:
            cause = exc.__cause__
            while cause is not None:
                if isinstance(cause, PrivacyBoundaryError):
                    raise cause from exc
                cause = cause.__cause__
            raise
