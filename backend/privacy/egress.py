"""Final pre-network check for paths in serialized model requests."""
from __future__ import annotations

import json
import hmac
import re
import secrets
from threading import RLock
from typing import Any

from backend.privacy.virtual_paths import PrivacyBoundaryError, VirtualPathRegistry

_REAL_PATH = re.compile(r"(?<![\w:])(?:[A-Za-z]:[\\/]|\\\\[^\\/\s]+[\\/]|/(?!vfs/)[A-Za-z0-9_.-]+/)[^\s\"']*")


def _strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _values(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _values(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _values(item)


class ModelEgressGuard:
    def __init__(self, registry: VirtualPathRegistry):
        self.registry = registry
        self._verified: dict[str, list[str]] = {}
        self._lock = RLock()
        self._audit_key = secrets.token_bytes(32)

    def check(self, session: str, payload: Any) -> None:
        known = self.registry.known_paths(session)
        sensitive_names = {
            re.split(r"[\\/]", path.rstrip("\\/"))[-1]
            for path in known.values()
            if re.split(r"[\\/]", path.rstrip("\\/"))[-1]
        }
        sensitive_names.update(self.registry.known_names(session).values())
        for value in _strings(payload):
            if _REAL_PATH.search(value):
                raise PrivacyBoundaryError("REAL_PATH_IN_MODEL_REQUEST")
            if any(path in value for path in known.values()):
                raise PrivacyBoundaryError("REAL_PATH_IN_MODEL_REQUEST")
        # Tool schema names and descriptions are static program text. A directory
        # named "target" must not make the target_dir parameter unusable.
        content = payload.get("messages", []) if isinstance(payload, dict) else payload
        messages = content if isinstance(content, list) else [content]
        for index, message in enumerate(messages):
          for value in _values(message):
            if any(re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", value)
                   for name in sensitive_names if len(name) >= 3):
                error = PrivacyBoundaryError("SENSITIVE_NAME_IN_MODEL_REQUEST")
                error.matched_name = next(name for name in sensitive_names if len(name) >= 3 and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", value))
                error.value_hash = hmac.digest(self._audit_key, value.encode("utf-8"), "sha256").hex()
                role = message.get("type", message.get("role")) if isinstance(message, dict) else None
                error.message_index = index
                error.message_role = role if role in {"human","ai","tool","user","assistant","system"} else "other"
                if isinstance(message, dict):
                    error.message_field = next((field for field in ("content","tool_calls","additional_kwargs","response_metadata") if value in _values(message.get(field))), "other")
                raise error

    def check_json_bytes(self, session: str, content: bytes) -> None:
        try:
            payload = json.loads(content)
        except (UnicodeError, ValueError) as exc:
            raise PrivacyBoundaryError("UNINSPECTABLE_MODEL_REQUEST") from exc
        self.check(session, payload)
        with self._lock:
            self._verified.setdefault(session, []).append(hmac.digest(self._audit_key, content, "sha256").hex())

    def verified_requests(self, session: str) -> list[str]:
        with self._lock:
            return list(self._verified.get(session, []))
