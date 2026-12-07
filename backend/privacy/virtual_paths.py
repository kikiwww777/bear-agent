"""Session-bound opaque addresses for local files and cached result sets."""
from __future__ import annotations

import ntpath
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from threading import RLock

from backend.utils.result_cache import get_result_cache

VIRTUAL_PATH = re.compile(r"/vfs/[fd]/[0-9a-f]{32}\b")
RESULT_ID = re.compile(r"result_[0-9a-f]{32}\Z")
NAME_ID = re.compile(r"name_[0-9a-f]{32}\Z")


class PrivacyBoundaryError(ValueError):
    """A model-visible reference cannot be used for this operation."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class _Entry:
    session: str
    value: str
    kind: str
    last_access: float
    identity: tuple[int, int] | None = None


class VirtualPathRegistry:
    """Keeps real paths and search handles outside model state and transcripts."""

    def __init__(self, ttl: int = 3600, max_entries: int = 10000):
        self.ttl = ttl
        self.max_entries = max_entries
        self._paths: dict[str, _Entry] = {}
        self._path_keys: dict[tuple[str, str, str], str] = {}
        self._results: dict[str, _Entry] = {}
        self._names: dict[str, _Entry] = {}
        self._roots: dict[str, set[str]] = {}
        self._lock = RLock()

    @staticmethod
    def _canonical(path: str) -> str:
        if not isinstance(path, str) or not path or "\x00" in path:
            raise PrivacyBoundaryError("INVALID_PATH")
        if any(part == ".." for part in path.replace("/", "\\").split("\\")):
            raise PrivacyBoundaryError("INVALID_PATH")
        if re.match(r"^[A-Za-z]:[\\/]", path) or path.startswith("\\\\"):
            drive, tail = ntpath.splitdrive(path)
            if ":" in tail:
                raise PrivacyBoundaryError("INVALID_PATH")
            physical = os.path.realpath(path) if os.name == "nt" else path
            normalized = ntpath.normpath(physical)
            share, suffix = ntpath.splitdrive(normalized)
            if share.lower().startswith(("\\\\wsl.localhost\\", "\\\\wsl$\\")):
                return share.lower() + suffix
            return ntpath.normcase(normalized)
        if not os.path.isabs(path):
            raise PrivacyBoundaryError("INVALID_PATH")
        return str(Path(path).resolve(strict=False))

    @staticmethod
    def _within(path: str, root: str) -> bool:
        module = ntpath if re.match(r"^[a-z]:\\|^\\\\", root) else os.path
        try:
            if root.startswith(("\\\\wsl.localhost\\", "\\\\wsl$\\")):
                return path == root or path.startswith(root.rstrip("\\") + "\\")
            return module.commonpath((root, path)) == root
        except ValueError:
            return False

    @staticmethod
    def _identity(path: str) -> tuple[int, int] | None:
        try:
            info = os.stat(path, follow_symlinks=False)
        except (OSError, ValueError):
            return None
        return info.st_dev, info.st_ino

    def _clean(self, now: float) -> None:
        expired = [key for key, entry in self._paths.items() if now - entry.last_access > self.ttl]
        for key in expired:
            entry = self._paths.pop(key)
            self._path_keys.pop((entry.session, self._canonical(entry.value), entry.kind), None)
        for key in [key for key, entry in self._results.items() if now - entry.last_access > self.ttl]:
            del self._results[key]
        for key in [key for key, entry in self._names.items() if now - entry.last_access > self.ttl]:
            del self._names[key]
        if len(self._paths) > self.max_entries:
            for key in sorted(self._paths, key=lambda k: self._paths[k].last_access)[:len(self._paths) - self.max_entries]:
                entry = self._paths.pop(key)
                self._path_keys.pop((entry.session, self._canonical(entry.value), entry.kind), None)

    def grant_root(self, session: str, path: str) -> None:
        from backend.runtime.protection import is_protected
        if is_protected(path):
            raise PrivacyBoundaryError('RUNTIME_STORAGE_FORBIDDEN')
        canonical = self._canonical(path)
        with self._lock:
            self._roots.setdefault(session, set()).add(canonical)

    def register_path(self, session: str, path: str, kind: str, *, grant: bool = False) -> str:
        from backend.runtime.protection import is_protected
        if is_protected(path):
            raise PrivacyBoundaryError('RUNTIME_STORAGE_FORBIDDEN')
        if kind not in {"file", "directory"}:
            raise PrivacyBoundaryError("INVALID_KIND")
        canonical = self._canonical(path)
        now = time.monotonic()
        with self._lock:
            self._clean(now)
            if grant:
                self._roots.setdefault(session, set()).add(canonical)
            if not any(self._within(canonical, root) for root in self._roots.get(session, ())):
                raise PrivacyBoundaryError("OUTSIDE_AUTHORIZED_ROOT")
            key = (session, canonical, kind)
            existing = self._path_keys.get(key)
            if existing and existing in self._paths:
                self._paths[existing].last_access = now
                return existing
            ref = f"/vfs/{'d' if kind == 'directory' else 'f'}/{secrets.token_hex(16)}"
            self._paths[ref] = _Entry(session, path, kind, now, self._identity(path))
            self._path_keys[key] = ref
            return ref

    def resolve_path(self, session: str, ref: str, operation: str, *, kind: str | None = None) -> str:
        if not VIRTUAL_PATH.fullmatch(ref):
            raise PrivacyBoundaryError("UNKNOWN_VIRTUAL_PATH")
        now = time.monotonic()
        with self._lock:
            entry = self._paths.get(ref)
            if entry is None:
                raise PrivacyBoundaryError("UNKNOWN_VIRTUAL_PATH")
            if entry.session != session:
                raise PrivacyBoundaryError("WRONG_SESSION")
            if now - entry.last_access > self.ttl:
                raise PrivacyBoundaryError("EXPIRED_VIRTUAL_PATH")
            if kind is not None and entry.kind != kind:
                raise PrivacyBoundaryError("WRONG_OBJECT_TYPE")
            canonical = self._canonical(entry.value)
            if not any(self._within(canonical, root) for root in self._roots.get(session, ())):
                raise PrivacyBoundaryError("OUTSIDE_AUTHORIZED_ROOT")
            if entry.identity is not None and self._identity(entry.value) != entry.identity:
                raise PrivacyBoundaryError("FILE_CHANGED")
            entry.last_access = now
            return entry.value

    def known_paths(self, session: str) -> dict[str, str]:
        with self._lock:
            return {ref: entry.value for ref, entry in self._paths.items() if entry.session == session}

    def register_result(self, session: str, internal_id: str, kind: str) -> str:
        ref = f"result_{secrets.token_hex(16)}"
        with self._lock:
            self._results[ref] = _Entry(session, internal_id, kind, time.monotonic())
        return ref

    def result_ref(self, session: str, internal_id: str) -> str:
        with self._lock:
            for ref, entry in self._results.items():
                if entry.session == session and entry.value == internal_id:
                    return ref
        raise PrivacyBoundaryError("UNKNOWN_RESULT_HANDLE")

    def resolve_result(self, session: str, ref: str, tool_name: str) -> str:
        if not RESULT_ID.fullmatch(ref):
            raise PrivacyBoundaryError("UNKNOWN_RESULT_HANDLE")
        with self._lock:
            entry = self._results.get(ref)
            if entry is None:
                raise PrivacyBoundaryError("UNKNOWN_RESULT_HANDLE")
            if entry.session != session:
                raise PrivacyBoundaryError("WRONG_SESSION")
            if time.monotonic() - entry.last_access > self.ttl:
                raise PrivacyBoundaryError("EXPIRED_RESULT_HANDLE")
            if tool_name == "find_duplicates" and entry.kind != "duplicates":
                raise PrivacyBoundaryError("WRONG_RESULT_TYPE")
            if tool_name == "search_files" and entry.kind != "search":
                raise PrivacyBoundaryError("WRONG_RESULT_TYPE")
            if get_result_cache().get(entry.value) is None:
                raise PrivacyBoundaryError("EXPIRED_RESULT_HANDLE")
            entry.last_access = time.monotonic()
            return entry.value

    def authorizes(self, session, path):
        from backend.runtime.protection import is_protected
        canonical = self._canonical(path)
        with self._lock:
            return not is_protected(path) and any(self._within(canonical, root)
                for root in self._roots.get(session, ()))

    def only_root(self, session: str) -> str:
        with self._lock:
            roots = self._roots.get(session, set())
            if len(roots) != 1:
                raise PrivacyBoundaryError("SEARCH_SCOPE_REQUIRED")
            return next(iter(roots))

    def register_name(self, session: str, name: str) -> str:
        if not name or name in {".", ".."} or "/" in name or "\\" in name or ":" in name:
            raise PrivacyBoundaryError("INVALID_NEW_NAME")
        ref = f"name_{secrets.token_hex(16)}"
        with self._lock:
            self._names[ref] = _Entry(session, name, "name", time.monotonic())
        return ref

    def resolve_name(self, session: str, ref: str) -> str:
        if not NAME_ID.fullmatch(ref):
            raise PrivacyBoundaryError("UNKNOWN_NAME_REFERENCE")
        with self._lock:
            entry = self._names.get(ref)
            if entry is None or entry.session != session or time.monotonic() - entry.last_access > self.ttl:
                raise PrivacyBoundaryError("UNKNOWN_NAME_REFERENCE")
            entry.last_access = time.monotonic()
            return entry.value

    def known_names(self, session: str) -> dict[str, str]:
        with self._lock:
            return {ref: entry.value for ref, entry in self._names.items() if entry.session == session}
