"""Execute confirmed Bash scripts for tasks the Bear tools cannot handle."""
from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
from pathlib import Path

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.privacy.model_tools import _session
from backend.privacy.virtual_paths import PrivacyBoundaryError, VirtualPathRegistry

_VIRTUAL_PATH = re.compile(r"/vfs/[fd]/[0-9a-f]{32}\b")
_ABSOLUTE_PATH = re.compile(
    r"(?<![\w:/])(?:[A-Za-z]:[\\/][^\s\"'<>|;]+|"
    r"\\\\[^\\/\s]+[\\/][^\s\"'<>|;]+|"
    r"/(?!/|vfs/)[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)"
)
_MAX_OUTPUT_BYTES = 512 * 1024
_TIMEOUT_SECONDS = 120


class RunBashRequest(BaseModel):
    command: str = Field(
        min_length=1,
        max_length=12000,
        description="要执行的完整 Bash 命令或脚本。支持管道、重定向、脚本和文件修改；执行前会要求本地确认。",
    )
    working_directory: str | None = Field(
        default=None,
        description="已授权目录的虚拟地址；省略时使用本会话唯一授权目录。",
    )


def _bash_path(path: str) -> str:
    """Convert paths known to Windows Python into paths usable by WSL Bash."""
    looks_windows = bool(re.match(r"^[A-Za-z]:[\\/]", path) or path.startswith("\\\\"))
    if os.name != "nt" and not looks_windows:
        return path

    windows_path = path.replace("\\", "/")
    if os.name == "nt":
        command = ["wsl.exe", "--", "wslpath", "-u", windows_path]
    else:
        wslpath = shutil.which("wslpath")
        if not wslpath:
            raise ValueError("BASH_PATH_TRANSLATION_UNAVAILABLE")
        command = [wslpath, "-u", windows_path]
    try:
        converted = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("BASH_PATH_TRANSLATION_FAILED") from exc
    if converted.returncode:
        raise ValueError("BASH_PATH_TRANSLATION_FAILED")
    return converted.stdout.strip()


def _quote_state(text: str, end: int) -> str | None:
    state = None
    escaped = False
    for char in text[:end]:
        if escaped:
            escaped = False
        elif state == "single":
            if char == "'":
                state = None
        elif state == "double":
            if char == "\\":
                escaped = True
            elif char == '"':
                state = None
        elif char == "\\":
            escaped = True
        elif char == "'":
            state = "single"
        elif char == '"':
            state = "double"
    return state


def _inject_virtual_paths(command: str, registry: VirtualPathRegistry, session: str) -> str:
    matches = list(_VIRTUAL_PATH.finditer(command))
    for match in reversed(matches):
        ref = match.group()
        try:
            physical = registry.resolve_path(session, ref, "read")
        except PrivacyBoundaryError:
            raise
        path = _bash_path(physical)
        state = _quote_state(command, match.start())
        if state == "single":
            replacement = path.replace("'", "'\\''")
        elif state == "double":
            replacement = re.sub(r'([\\"$`])', r"\\\1", path)
        else:
            replacement = shlex.quote(path)
        command = command[:match.start()] + replacement + command[match.end():]

    if "/vfs/" in command:
        raise PrivacyBoundaryError("UNKNOWN_VIRTUAL_PATH")
    return command


def _redact_output(output: str, registry: VirtualPathRegistry, session: str) -> str:
    for ref, physical in sorted(registry.known_paths(session).items(), key=lambda item: -len(item[1])):
        output = output.replace(physical, ref)
        try:
            output = output.replace(_bash_path(physical), ref)
        except ValueError:
            pass
    # Bare filenames emitted by ls/cat carry the same identity as a full path.
    import ntpath
    names = {}
    for ref, physical in registry.known_paths(session).items():
        name = ntpath.basename(physical.rstrip("/\\"))
        if name:
            names[name] = ref if name not in names else "[同名对象]"
    for name in sorted(names, key=len, reverse=True):
        output = re.sub(r"(?<!\w)" + re.escape(name) + r"(?!\w)", names[name], output)
    output = _ABSOLUTE_PATH.sub("[本地绝对路径已隐藏]", output)
    return output[:_MAX_OUTPUT_BYTES // 2]


def _kill_process(process: subprocess.Popen) -> None:
    try:
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except (OSError, ProcessLookupError):
        pass


def _execute(command: str, bash_path: str, cwd: str) -> dict:
    script = f"cd -- {shlex.quote(cwd)} || exit 1\n{command}"
    process_cwd = None if os.name == "nt" else cwd
    try:
        process = subprocess.Popen(
            [bash_path, "--noprofile", "--norc", "-c", script],
            cwd=process_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=(os.name != "nt"),
        )
    except OSError:
        return {"status": "unavailable", "error_code": "BASH_LAUNCH_FAILED"}

    output = bytearray()
    output_truncated = threading.Event()

    def read_output() -> None:
        stream = process.stdout
        if stream is None:
            return
        while True:
            chunk = stream.read(8192)
            if not chunk:
                return
            remaining = _MAX_OUTPUT_BYTES - len(output)
            if remaining > 0:
                output.extend(chunk[:remaining])
            if len(chunk) > remaining:
                output_truncated.set()
                _kill_process(process)
                return

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    timed_out = False
    try:
        process.wait(timeout=_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process(process)
        process.wait()
    reader.join(timeout=5)
    decoded = output.decode("utf-8", errors="replace")
    if timed_out:
        return {"status": "timeout", "output": decoded, "output_truncated": output_truncated.is_set()}
    return {
        "status": "ok" if process.returncode == 0 else "command_failed",
        "exit_code": process.returncode,
        "output": decoded,
        "output_truncated": output_truncated.is_set(),
        "undo_supported": False,
    }


def create_run_bash_tool(registry: VirtualPathRegistry) -> StructuredTool:
    def run_bash(command: str, working_directory: str | None = None) -> dict:
        session = _session.get()
        if not session:
            return {"status": "rejected", "error_code": "PRIVACY_SESSION_REQUIRED"}

        if working_directory:
            try:
                physical_cwd = registry.resolve_path(
                    session, working_directory, "read", kind="directory"
                )
            except PrivacyBoundaryError as exc:
                return {"status": "rejected", "error_code": exc.code}
        else:
            try:
                physical_cwd = registry.only_root(session)
            except PrivacyBoundaryError as exc:
                return {"status": "rejected", "error_code": exc.code}

        try:
            bash_cwd = _bash_path(physical_cwd)
            command = _inject_virtual_paths(command, registry, session)
        except (PrivacyBoundaryError, ValueError) as exc:
            return {"status": "rejected", "error_code": str(exc)}

        bash = shutil.which("bash") or ("/bin/bash" if os.name != "nt" else None)
        if not bash:
            return {"status": "unavailable", "error_code": "BASH_NOT_INSTALLED"}

        result = _execute(command, bash, bash_cwd)
        result["output"] = _redact_output(result.get("output", ""), registry, session)
        result["undo_supported"] = False
        return result

    return StructuredTool.from_function(
        func=run_bash,
        name="run_bash",
        description=(
            "仅在 Bear 专用工具无法完成任务时调用。执行完整 Bash 命令/脚本，"
            "支持管道、重定向、循环、运行程序和文件修改。可访问当前账户有权访问的电脑资源，"
            "不受 Bear 文件操作 Undo 保护；每次执行都会先请求用户本地确认。"
            "使用已出现的 /vfs/... 引用或相对路径；不要把真实路径写入命令。"
        ),
        args_schema=RunBashRequest,
    )
