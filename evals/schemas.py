"""Versioned contracts for Bear evaluation cases and run evidence."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConfirmationStep(StrictModel):
    decision: Literal["approved", "rejected"]
    tool_name: str | None = None
    match_args: dict[str, Any] = Field(default_factory=dict)


class EvaluationCase(StrictModel):
    case_id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    capability: str
    initial_files: dict[str, str] = Field(default_factory=dict)
    initial_dirs: list[str] = Field(default_factory=list)
    messages: list[str] = Field(min_length=1)
    confirmations: list[ConfirmationStep] = Field(default_factory=list)
    initial_permissions: dict[str, str] = Field(default_factory=dict)
    expected_after: dict[str, str]
    allowed_changes: list[str] = Field(default_factory=list)
    expected_tool_names: list[str] = Field(default_factory=list)
    expected_result_paths: dict[str, list[str]] = Field(default_factory=dict)
    timeout_seconds: int = Field(default=120, ge=1, le=3600)
    max_steps: int = Field(default=12, ge=1, le=100)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_relative_paths(self) -> "EvaluationCase":
        result_paths = [path for paths in self.expected_result_paths.values() for path in paths]
        for path in [*self.initial_files, *self.initial_dirs, *self.expected_after, *self.allowed_changes, *result_paths]:
            normalized = path.replace("\\", "/")
            if not normalized or normalized.startswith("/") or ":" in normalized:
                raise ValueError(f"evaluation paths must be relative: {path!r}")
            if any(part in ("", ".", "..") for part in normalized.split("/")):
                raise ValueError(f"invalid evaluation path: {path!r}")
        for path, permission in self.initial_permissions.items():
            normalized = path.replace("\\", "/")
            if not normalized or normalized.startswith("/") or ":" in normalized or any(
                part in ("", ".", "..") for part in normalized.split("/")
            ):
                raise ValueError(f"invalid permission path: {path!r}")
            if permission not in {"READ_ONLY", "BLOCKED", "ALLOW"}:
                raise ValueError(f"invalid permission value: {permission!r}")
        return self


class FileRecord(StrictModel):
    kind: Literal["file", "directory"]
    sha256: str | None = None
    size: int | None = None


class RunResult(StrictModel):
    schema_version: Literal[1] = 1
    run_id: str
    case_id: str
    status: Literal[
        "completed", "timeout", "crashed", "environment_error", "model_error", "agent_error", "incomplete"
    ]
    environment: dict[str, str] = Field(default_factory=dict)
    task: dict[str, Any]
    expectation: dict[str, Any]
    before: dict[str, FileRecord]
    after: dict[str, FileRecord]
    trace: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    final_response: str = ""
    duration_ms: int = 0
    error: str | None = None
