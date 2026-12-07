"""Explicit, local OpenWiki generation boundary."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from dotenv import dotenv_values


class OpenWikiRunner:
    def __init__(self, repository_root: str | Path, *, executable: str | None = None) -> None:
        self.repository_root = Path(repository_root).expanduser().resolve()
        self.executable = executable or self._discover_executable()

    @staticmethod
    def _discover_executable() -> str | None:
        configured = os.environ.get("OPENWIKI_BIN")
        if configured:
            return configured
        on_path = shutil.which("openwiki")
        if on_path:
            return on_path
        checkout = os.environ.get("OPENWIKI_ROOT")
        if checkout:
            candidate = Path(checkout).expanduser() / "dist" / "cli" / "cli.js"
            if candidate.is_file():
                return str(candidate)
        local_checkout = Path(__file__).resolve().parents[3] / "external_repos" / "openwiki"
        candidate = local_checkout / "dist" / "cli" / "cli.js"
        if candidate.is_file():
            return str(candidate)
        return None

    @staticmethod
    def _environment() -> dict[str, str]:
        env = dict(os.environ)
        bear_root = Path(__file__).resolve().parents[2]
        dotenv_path = bear_root / ".env"
        file_env = {
            key: value
            for key, value in dotenv_values(dotenv_path).items()
            if value is not None
        }

        # Bear uses Anthropic-compatible names for its configured gateway;
        # OpenWiki expects the provider's canonical API key and model variables.
        token = file_env.get("ANTHROPIC_AUTH_TOKEN") or file_env.get("ANTHROPIC_API_KEY")
        token = token or env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN")
        base_url = file_env.get("ANTHROPIC_BASE_URL") or env.get("ANTHROPIC_BASE_URL")
        model = file_env.get("ANTHROPIC_MODEL") or file_env.get("OPENWIKI_MODEL_ID")
        model = model or env.get("OPENWIKI_MODEL_ID") or env.get("ANTHROPIC_MODEL")

        if token:
            env["ANTHROPIC_API_KEY"] = token
            env["OPENWIKI_PROVIDER"] = file_env.get("OPENWIKI_PROVIDER") or "anthropic"
        if base_url:
            env["ANTHROPIC_BASE_URL"] = base_url
        if model:
            env["OPENWIKI_MODEL_ID"] = model
        env["OPENWIKI_OUTPUT_MODE"] = "repository"
        return env

    def update(self, *, initialize: bool = False, timeout: int = 900) -> dict:
        if not self.executable:
            return {"status": "unavailable", "reason": "openwiki_not_found"}
        command = [self.executable, "--init" if initialize else "--update", "--print"]
        try:
            completed = subprocess.run(
                command, cwd=self.repository_root, env=self._environment(),
                capture_output=True, text=True, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            return {"status": "timeout", "command": command}
        last_update_status = None
        try:
            metadata_path = self.repository_root / "openwiki" / ".last-update.json"
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            last_update_status = metadata.get("status")
        except (OSError, ValueError):
            pass
        status = "failed" if completed.returncode else "ok"
        if completed.returncode == 0 and last_update_status == "interrupted":
            status = "partial"
        result = {
            "status": status,
            "returncode": completed.returncode,
            "last_update_status": last_update_status,
            "stdout": completed.stdout[-4000:],
            "stderr": completed.stderr[-2000:],
        }
        if completed.returncode:
            result["failure_category"] = self._failure_category(completed.stderr)
        return result

    @staticmethod
    def _failure_category(stderr: str) -> str:
        lowered = stderr.lower()
        if "insufficient balance" in lowered or "billing_error" in lowered:
            return "insufficient_balance"
        if "401" in lowered or "403" in lowered or "authentication" in lowered:
            return "authentication"
        if "429" in lowered or "rate limit" in lowered:
            return "rate_limit"
        return "openwiki_error"

