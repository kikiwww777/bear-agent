"""Convert pasted local paths before any user message enters an agent state."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

from backend.privacy.virtual_paths import PrivacyBoundaryError, VirtualPathRegistry

_WINDOWS_PATH = r"(?:[A-Za-z]:[\\/]|\\\\(?:[^\\/\s]+)[\\/][^\\/\s]+)[^\s\"'，。；;,]*"
_POSIX_PATH = r"/(?:[^\s\"'，。；;,]+)"
_QUOTED = re.compile(r"(?P<quote>[\"'`])(?P<path>(?:[A-Za-z]:[\\/]|\\\\|/)[^\n]*?)(?P=quote)")
_UNQUOTED = re.compile(rf"(?<![A-Za-z0-9:/])(?:{_WINDOWS_PATH}|{_POSIX_PATH})")
_RENAME = re.compile(r"(?P<verb>重命名为|改名为|rename\s+to)\s*(?P<quote>[\"'`]?)(?P<name>[^\s\"'`，。；;,]+)(?P=quote)", re.IGNORECASE)
_DRIVE_RELATIVE = re.compile(r"(?<!\w)[A-Za-z]:(?![\\/])[^\s，。；;,]+")
_RELATIVE_PATH = re.compile(r"(?<![\w./\\:])(?:\.{1,2}[\\/]|[\w.-]+[\\/])[^\s，。；;,]+")


class InputPrivacyGateway:
    def __init__(
        self,
        registry: VirtualPathRegistry,
        *,
        confirm_path: Callable[[str], str | tuple[str, str] | None] | None = None,
    ) -> None:
        self.registry = registry
        self.confirm_path = confirm_path

    def sanitize(self, session: str, message: str) -> str:
        """Replace explicitly confirmed paths with opaque local references."""
        spans: list[tuple[int, int, str]] = []
        quoted_ranges: list[tuple[int, int]] = []
        for match in _QUOTED.finditer(message):
            path = match.group("path")
            if path.startswith("/vfs/") or not self._looks_like_path(path):
                continue
            spans.append((match.start("path"), match.end("path"), path))
            quoted_ranges.append(match.span())
        for match in _UNQUOTED.finditer(message):
            if any(start <= match.start() < end for start, end in quoted_ranges):
                continue
            text = match.group()
            if text.startswith("/vfs/"):
                continue
            spans.append((match.start(), match.end(), text))
        for start, end, candidate in sorted(spans, reverse=True):
            candidate = candidate.rstrip(".!?！？")
            end = start + len(candidate)
            confirmed = self.confirm_path(candidate) if self.confirm_path else candidate
            if not confirmed:
                raise PrivacyBoundaryError("PATH_CONFIRMATION_REQUIRED")
            declared_kind = None
            if isinstance(confirmed, tuple):
                confirmed, declared_kind = confirmed
            # An unquoted path followed by an ASCII word may contain spaces.
            # Reject it even if the user confirmed the first fragment locally.
            if end < len(message) and message[end] == " ":
                suffix = message[end + 1:].split(" ", 1)[0]
                if suffix and ("\\" in suffix or "/" in suffix or suffix[0].isascii() and suffix[0].isalnum()):
                    raise PrivacyBoundaryError("AMBIGUOUS_PASTED_PATH")
            lead = message[max(0, start - 12):start].strip().lower()
            destination = lead.endswith(("到", "至", "to", "into", "目录", "文件夹"))
            kind = declared_kind or ("directory" if destination or confirmed.endswith(("/", "\\")) or Path(confirmed).is_dir() else "file")
            ref = self.registry.register_path(session, confirmed, kind, grant=True)
            message = message[:start] + ref + message[end:]
        message = _RENAME.sub(lambda match: (
            match.group("verb") + " " + self.registry.register_name(session, match.group("name"))
        ), message)
        if _DRIVE_RELATIVE.search(message):
            raise PrivacyBoundaryError("AMBIGUOUS_PASTED_PATH")
        if any(not match.group().startswith(("/vfs/", "vfs/"))
               for match in _RELATIVE_PATH.finditer(message)):
            raise PrivacyBoundaryError("RELATIVE_PATH_NEEDS_LOCAL_RESOLUTION")
        return message

    @staticmethod
    def _looks_like_path(value: str) -> bool:
        return bool(re.match(r"^(?:[A-Za-z]:[\\/]|\\\\|/)", value))
