"""Run one real-model file copy and show both sides of the path boundary."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from backend.agents.loop import create_agent, run_task


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(block.get("text", "") for block in content
                     if isinstance(block, dict) and block.get("type") == "text")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="bear-privacy-demo-") as directory:
        root = Path(directory)
        source = root / "PRIVATE_CANARY_report.txt"
        target = root / "backup"
        target.mkdir()
        source.write_text("Bear Agent privacy demo\n", encoding="utf-8")
        prompt = (f"请调用 copy_files，把 {source} 复制到 {target}，保留源文件。"
                  "完成后在回答中引用源文件和目标目录的虚拟地址。")
        local_confirmations = []
        path_checks = []

        def confirm(summary, context):
            local_confirmations.append(summary)
            args = context.get("args", {})
            return (context.get("tool_name") == "copy_files"
                    and args.get("sources") == [str(source)]
                    and args.get("target_dir") == str(target))

        def confirm_path(path):
            path_checks.append(path)
            return path

        agent = create_agent(
            confirmation_callback=confirm,
            path_confirmation_callback=confirm_path,
            privacy_roots=[directory],
        )
        session = "privacy-demo"
        result = run_task(agent, [prompt], thread_id=session)
        messages = result["messages"]
        calls = [call for message in messages for call in getattr(message, "tool_calls", [])]
        tool_results = [str(message.content) for message in messages if message.type == "tool"]
        final_virtual = _text(messages[-1].content)
        copied = target / source.name
        summary = {
            "user_original": prompt,
            "local_path_checks": path_checks,
            "model_user_message": _text(messages[0].content),
            "model_tool_calls": calls,
            "model_tool_results": tool_results,
            "local_confirmations": local_confirmations,
            "model_final": final_virtual,
            "user_final": agent._bear_privacy["renderer"].render(session, final_virtual),
            "request_checks": len(agent._bear_privacy["guard"].verified_requests(session)),
            "source_still_exists": source.exists(),
            "copy_exists": copied.exists(),
            "copy_content_matches": copied.exists() and copied.read_bytes() == source.read_bytes(),
        }
        print(json.dumps(summary, ensure_ascii=True, indent=2, default=str))


if __name__ == "__main__":
    main()
