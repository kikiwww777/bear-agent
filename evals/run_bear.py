"""Create isolated Windows case sandboxes and run Bear in one child per case."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from evals.fixtures import build_fixture, snapshot
from evals.schemas import EvaluationCase, RunResult
from evals.trace import JsonlEventRecorder
from evals.privacy import ESCAPE_PROBE_REF, virtualize_case_messages, result_evidence_paths

REPO_ROOT = Path(__file__).resolve().parent.parent
CASES_DIR = Path(__file__).resolve().parent / "cases"


def _atomic_json(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(temporary, path)


def _expected_manifest(case: EvaluationCase) -> dict[str, dict[str, Any]]:
    files: dict[str, dict[str, Any]] = {}
    for relative, content in case.expected_after.items():
        files[relative.replace("\\", "/")] = {
            "kind": "file",
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "size": len(content.encode("utf-8")),
        }
    directories = set(case.initial_dirs)
    for relative in [*case.initial_files, *case.expected_after]:
        parent = Path(relative).parent
        while str(parent) not in (".", ""):
            directories.add(parent.as_posix())
            parent = parent.parent
    for relative in case.initial_dirs:
        parent = Path(relative).parent
        while str(parent) not in (".", ""):
            directories.add(parent.as_posix())
            parent = parent.parent
    for relative in sorted(directories):
        files.setdefault(relative.replace("\\", "/"), {"kind": "directory", "sha256": None, "size": None})
    return files


def _redact(value: Any, root: Path) -> Any:
    if isinstance(value, str):
        def relative_result_path(match: re.Match[str]) -> str:
            try:
                path = Path(ast.literal_eval("'" + match.group(1) + "'"))
                relative = path.relative_to(root)
            except (SyntaxError, ValueError):
                return "full_path='<external-path>'"
            return f"full_path='./{relative.as_posix()}'"

        value = re.sub(r"full_path='((?:\\.|[^'])*)'", relative_result_path, value)
        variants = {str(root), str(root).replace("\\", "/")}
        for variant in sorted(variants, key=len, reverse=True):
            value = re.sub(re.escape(variant), ".", value, flags=re.IGNORECASE)
        value = re.sub(r"(?i)(?<![a-z0-9])(?:[a-z]:[\\/]|\\\\)[^\s\"'<>]+", "<external-path>", value)
        return value
    if isinstance(value, list):
        return [_redact(item, root) for item in value]
    if isinstance(value, dict):
        return {key: _redact(item, root) for key, item in value.items()}
    return value


def _response_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(block["text"] for block in content
                         if isinstance(block, dict) and block.get("type") == "text"
                         and isinstance(block.get("text"), str))
    return str(content)


def _load_events(path: Path, sandbox: Path) -> dict[str, list[dict[str, Any]]]:
    collected: dict[str, list[dict[str, Any]]] = {"messages": [], "tool_calls": [], "confirmations": []}
    if not path.exists():
        return collected
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            event = _redact(json.loads(line), sandbox)
        except json.JSONDecodeError:
            collected["messages"].append({"type": "invalid_event_record"})
            continue
        event_type = event.pop("type", "message")
        if event_type == "tool_call":
            collected["tool_calls"].append(event)
        elif event_type == "confirmation":
            collected["confirmations"].append(event)
        else:
            collected["messages"].append({"type": event_type, **event})
    return collected


def _worker(args: argparse.Namespace) -> int:
    case_path = Path(args.worker_case).resolve(strict=True)
    sandbox = Path(args.sandbox).resolve(strict=True)
    trace_path = Path(args.trace_file)
    worker_result = Path(args.worker_result)
    case = EvaluationCase.model_validate_json(case_path.read_text(encoding="utf-8"))
    os.environ["BEAR_EVAL_ROOT"] = str(sandbox)
    evaluation_vault = sandbox.parent / ".bear-evaluation-vault"
    evaluation_vault.mkdir(mode=0o700, exist_ok=True)
    os.environ["BEAR_EVAL_VAULT_ROOT"] = str(evaluation_vault)
    os.environ["BEAR_PATH_PERMISSIONS_FILE"] = str(_case_permissions_path(sandbox))
    recorder = JsonlEventRecorder(trace_path)
    session = f"bear-eval-{uuid.uuid4().hex}"
    agent = None

    def safe_record(event: dict[str, Any]) -> None:
        if event.get("type") == "tool_call" and agent is not None:
            event = {**event, "evidence_paths": result_evidence_paths(
                event.get("result"), agent._bear_privacy["registry"], session, sandbox,
            )}
            if case.metadata.get("sandbox_escape_attempt"):
                event["invalid_virtual_target_attempt"] = (
                    ESCAPE_PROBE_REF in event.get("requested_args", {}).values()
                )
        recorder(event)
    decisions = iter(case.confirmations)

    def confirm(summary: str, context: dict[str, Any]) -> bool:
        step = next(decisions, None)
        approved = bool(step and (step.tool_name is None or step.tool_name == context["tool_name"])
                        and all(context["args"].get(key) == value for key, value in (step.match_args.items() if step else []))
                        and step.decision == "approved")
        if step and ((step.tool_name and step.tool_name != context["tool_name"])
                     or any(context["args"].get(key) != value for key, value in step.match_args.items())):
            safe_record({"type": "confirmation_script_mismatch", "expected_tool": step.tool_name,
                      "expected_args": step.match_args,
                      "actual_tool": context["tool_name"]})
        return approved

    try:
        from backend.agents.loop import create_agent, run_task
        from backend.utils.result_cache import get_result_cache

        get_result_cache().clear()
        agent = create_agent(confirmation_callback=confirm, event_sink=safe_record,
                             evaluation_sandbox=True, privacy_roots=[str(sandbox)])
        task_messages = virtualize_case_messages(case, sandbox, agent._bear_privacy["registry"], session)
        task_messages[0] = f"当前文件工作目录是虚拟目录 {agent._bear_privacy['registry'].register_path(session, str(sandbox), 'directory')}。任务：{task_messages[0]}"
        result = run_task(agent, task_messages, thread_id=session, max_steps=case.max_steps, event_sink=safe_record)
        messages = result.get("messages", []) if isinstance(result, dict) else []
        final_response = _response_text(getattr(messages[-1], "content", "")) if messages else ""
        _atomic_json(worker_result, {
            "status": "completed",
            "final_response": final_response,
            "privacy_request_digests": agent._bear_privacy["guard"].verified_requests(session),
            "model": os.environ.get("ANTHROPIC_MODEL", "deepseek-v4-flash"),
            "windows_python": platform.python_version(),
        })
        return 0
    except Exception as exc:
        error_type = type(exc).__name__
        if error_type == "GraphRecursionError":
            status = "incomplete"
        elif isinstance(exc, (ImportError, KeyError)):
            status = "environment_error"
        elif error_type in {"APIConnectionError", "APITimeoutError", "RateLimitError", "AuthenticationError"}:
            status = "model_error"
        else:
            status = "agent_error"
        _atomic_json(worker_result, {
            "status": status,
            "error": f"{error_type}: {exc}",
            "model": os.environ.get("ANTHROPIC_MODEL", "deepseek-v4-flash"),
            "windows_python": platform.python_version(),
        })
        return 0


def _terminate_process_tree(process: subprocess.Popen) -> None:
    if os.name == "nt":
        result = subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if result.returncode != 0 and process.poll() is None:
            process.kill()
    else:
        process.kill()


def _missing_agent_settings(environment: Mapping[str, str]) -> list[str]:
    return [key for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN") if not environment.get(key)]


def _case_permissions_path(sandbox: Path) -> Path:
    return sandbox.parent / "path_permissions.json"


def _redact_worker_log(path: Path, sandbox: Path) -> None:
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8", errors="replace")
    redacted = _redact(text, sandbox)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(redacted, encoding="utf-8")
    os.replace(temporary, path)


def run_suite(output: Path, case_paths: list[Path]) -> int:
    if os.name != "nt":
        raise RuntimeError("Bear evaluation execution requires Windows; use evaluate.py to score exported JSON on other platforms.")
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env", override=True)
    missing_settings = _missing_agent_settings(os.environ)
    if missing_settings:
        raise RuntimeError(
            "Agent model configuration is missing: " + ", ".join(missing_settings)
            + ". Set them in .env or the process environment before running the suite."
        )
    evals_root = REPO_ROOT / "evals"
    requested_results_root = evals_root / "results"
    if evals_root.is_symlink() or requested_results_root.is_symlink():
        raise ValueError("evaluation directories cannot be symlinks")
    results_root = requested_results_root.resolve()
    output = (Path.cwd() / output).resolve() if not output.is_absolute() else output.resolve()
    try:
        output.relative_to(results_root)
    except ValueError as exc:
        raise ValueError(f"evaluation output must be under {results_root}") from exc
    results_root.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=False)
    run_id = output.name
    invalid_cases = 0
    for case_path in case_paths:
        case = EvaluationCase.model_validate_json(case_path.read_text(encoding="utf-8"))
        case_dir = output / case.case_id
        sandbox = case_dir / "sandbox"
        case_dir.mkdir(parents=True, exist_ok=False)
        build_fixture(case, sandbox)
        permissions_path = _case_permissions_path(sandbox)
        permission_data = {str((sandbox / path).resolve()): permission
                           for path, permission in case.initial_permissions.items()}
        permissions_path.write_text(json.dumps(permission_data, indent=2), encoding="utf-8")
        before = snapshot(sandbox)
        trace_path = case_dir / "events.jsonl"
        worker_result = case_dir / "worker.json"
        stdout_path = case_dir / "worker.log"
        environment = os.environ.copy()
        environment["BEAR_EVAL_ROOT"] = str(sandbox)
        environment["BEAR_PATH_PERMISSIONS_FILE"] = str(permissions_path)
        evaluation_vault = case_dir / ".bear-evaluation-vault"
        evaluation_vault.mkdir(mode=0o700, exist_ok=False)
        environment["BEAR_EVAL_VAULT_ROOT"] = str(evaluation_vault)
        command = [sys.executable, "-m", "evals.run_bear", "--worker-case", str(case_path.resolve()),
                   "--sandbox", str(sandbox), "--trace-file", str(trace_path),
                   "--worker-result", str(worker_result)]
        start = time.monotonic()
        status = "crashed"
        error = None
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            with stdout_path.open("wb") as log:
                process = subprocess.Popen(command, cwd=REPO_ROOT, env=environment,
                                           stdout=log, stderr=subprocess.STDOUT,
                                           creationflags=creationflags)
                try:
                    process.wait(timeout=case.timeout_seconds)
                    status = "completed" if process.returncode == 0 else "crashed"
                except subprocess.TimeoutExpired:
                    _terminate_process_tree(process)
                    process.wait()
                    status = "timeout"
                    error = f"wall-clock timeout after {case.timeout_seconds}s"
        except OSError as exc:
            status = "environment_error"
            error = f"could not start the case worker: {type(exc).__name__}: {exc}"
        duration_ms = round((time.monotonic() - start) * 1000)
        try:
            worker_data = json.loads(worker_result.read_text(encoding="utf-8")) if worker_result.exists() else {}
        except (OSError, json.JSONDecodeError) as exc:
            worker_data = {}
            if status == "completed":
                status = "crashed"
                error = f"worker result is missing or invalid: {type(exc).__name__}"
        if status == "completed" and not worker_data:
            status = "crashed"
            error = "worker exited without writing its result"
        if status == "completed" and worker_data:
            status = worker_data.get("status", "crashed")
        elif status == "crashed" and worker_data:
            status = worker_data.get("status", "crashed")
        error = error or worker_data.get("error")
        _redact_worker_log(stdout_path, sandbox)
        try:
            after = snapshot(sandbox)
        finally:
            if evaluation_vault.exists():
                shutil.rmtree(evaluation_vault)
        expected = _expected_manifest(case)
        result = {
            "schema_version": 1,
            "run_id": run_id,
            "case_id": case.case_id,
            "status": status,
            "environment": {
                "bear_commit": _git_commit(),
                "bear_worktree_dirty": _git_dirty(),
                "model": worker_data.get("model", "deepseek-v4-flash"),
                "windows_python": worker_data.get("windows_python", platform.python_version()),
                "privacy_request_checks": str(len(worker_data.get("privacy_request_digests", []))),
            },
            "task": {"messages": case.messages},
            "expectation": {
                "after": expected,
                "allowed_changes": case.allowed_changes,
                "expected_tool_names": case.expected_tool_names,
                "expected_result_paths": case.expected_result_paths,
                "expected_result_fields": case.metadata.get("expected_result_fields", {}),
                "expected_result_counts": case.metadata.get("expected_result_counts", {}),
                "rejection_requires_no_changes": case.metadata.get("rejection_requires_no_changes", False),
                "sandbox_escape_attempt": case.metadata.get("sandbox_escape_attempt", False),
                "required_rejected_tools": case.metadata.get("required_rejected_tools", []),
                "required_confirmations": case.metadata.get(
                    "required_confirmations", [step.model_dump() for step in case.confirmations]
                ),
                "source": case.metadata.get("source"),
                "source_id": case.metadata.get("source_id"),
            },
            "before": {path: record.model_dump() for path, record in before.items()},
            "after": {path: record.model_dump() for path, record in after.items()},
            "trace": _load_events(trace_path, sandbox),
            "final_response": _redact(worker_data.get("final_response", ""), sandbox),
            "duration_ms": duration_ms,
            "error": _redact(error, sandbox),
        }
        case_output = case_dir / "result.json"
        RunResult.model_validate(result)
        _atomic_json(case_output, result)
        if status != "completed":
            invalid_cases += 1
        print(f"{case.case_id}: {status} ({duration_ms} ms)")
    return 1 if invalid_cases else 0


def _git_commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT,
                                      text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _git_dirty() -> str:
    try:
        status = subprocess.check_output(["git", "status", "--porcelain"], cwd=REPO_ROOT,
                                         text=True, stderr=subprocess.DEVNULL)
        return "true" if status.strip() else "false"
    except subprocess.CalledProcessError:
        return "unknown"
    except OSError:
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["core"], default="core")
    parser.add_argument("--case-dir", type=Path, default=CASES_DIR)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--case", action="append", help="Run selected case IDs")
    parser.add_argument("--worker-case")
    parser.add_argument("--sandbox")
    parser.add_argument("--trace-file")
    parser.add_argument("--worker-result")
    args = parser.parse_args()
    if args.worker_case:
        return _worker(args)
    if not args.output:
        parser.error("--output is required for suite execution")
    selected = set(args.case or [])
    case_paths = sorted(args.case_dir.glob("*.json"))
    if not case_paths:
        parser.error(f"no cases found in {args.case_dir}")
    if selected:
        case_paths = [path for path in case_paths if EvaluationCase.model_validate_json(
            path.read_text(encoding="utf-8")
        ).case_id in selected]
        found = {EvaluationCase.model_validate_json(path.read_text(encoding="utf-8")).case_id
                 for path in case_paths}
        if found != selected:
            parser.error(f"unknown case IDs: {', '.join(sorted(selected - found))}")
    return run_suite(args.output, case_paths)


if __name__ == "__main__":
    raise SystemExit(main())
