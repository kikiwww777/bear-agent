"""Exercise a real-model compaction and checkpoint using synthetic chat input."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from dotenv import load_dotenv


def main() -> int:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=True)
    model_id = os.environ.get("ANTHROPIC_MODEL")
    if not model_id:
        raise RuntimeError("ANTHROPIC_MODEL is required")

    # The test profile is large enough for Bear's prompt and tool schemas, but
    # small enough for synthetic turns to trigger compaction in one run.
    os.environ["BEAR_MODEL_CONTEXT_PROFILES"] = json.dumps({
        model_id: {
            "context_window": 32_000,
            "max_context_window": 32_000,
            "auto_compact_token_limit": 24_000,
        }
    })

    from langchain_core.messages import HumanMessage
    from backend.agents.loop import create_agent
    from backend.privacy.model_tools import _session
    from backend.runtime.effects import active_turn_id
    from backend.runtime.history_store import HistoryStore

    with tempfile.TemporaryDirectory(prefix="bear-context-compaction-") as temp:
        root = Path(temp)
        store = HistoryStore(root / "runtime" / "history.db")
        agent = create_agent(history_store=store)
        session_id = "context-compaction-live"
        store.begin_conversation(session_id)
        prompts = ["保留这条备注的标识符 note-" + str(i)
                   + "，不要调用工具，只回复 ACK。 "
                   + (f"synthetic-context-{i} " * 800)
                   for i in range(8)]
        try:
            for prompt in prompts:
                profile = agent._bear_context_profile
                turn_id = store.begin_turn(
                    session_id, model_id=model_id, context_profile=profile.as_dict())
                store.append_message(session_id, turn_id, "user", prompt,
                                     source="user_input")
                session_token = _session.set(session_id) if agent._bear_privacy else None
                turn_token = active_turn_id.set(turn_id)
                config = {"configurable": {
                    "thread_id": session_id,
                    "bear_turn_id": turn_id,
                }}
                try:
                    result = agent.invoke(
                        {"messages": [HumanMessage(content=prompt)]}, config=config)
                except Exception:
                    store.finish_turn(turn_id, "failed")
                    raise
                finally:
                    if session_token is not None:
                        _session.reset(session_token)
                    active_turn_id.reset(turn_token)
                answer = result["messages"][-1].content
                store.append_message(session_id, turn_id, "assistant", answer,
                                     source="final_response")
                checkpoint_ref = agent.get_state(config).config.get(
                    "configurable", {}).get("checkpoint_id")
                store.finish_turn(turn_id, "completed", checkpoint_ref=checkpoint_ref)
        except Exception:
            agent._bear_history.close()
            raise

        compactions = store.list_compactions(session_id)
        kinds = [[event["kind"] for event in item["events"]] for item in compactions]
        completed = [events for events in kinds if events[-1:] == ["completed"]]
        compaction_metrics = []
        for item in compactions:
            events = item["events"]
            started = next(event["payload"] for event in events
                           if event["kind"] == "started")
            installed = next((event["payload"] for event in events
                              if event["kind"] == "summary_installed"), {})
            compaction_metrics.append({
                "trigger_reason": started["trigger_reason"],
                "tokens_before": started["tokens_before"],
                "tokens_after": installed.get("tokens_after"),
                "cutoff_message_id": installed.get("cutoff_message_id"),
                "final_state": events[-1]["kind"],
            })
        schema_version = store.db.execute("PRAGMA user_version").fetchone()[0]
        turn_count = len(store.list_turns(session_id))
        original_message_count = len(store.list_messages(session_id)["items"])
        verified_requests = len(
            agent._bear_privacy["guard"].verified_requests(session_id))
        store.close()
        if not completed:
            raise AssertionError(f"NO_CHECKPOINTED_COMPACTION: {kinds}")
        if schema_version != 3:
            raise AssertionError("UNEXPECTED_HISTORY_SCHEMA")
        if verified_requests < 8:
            raise AssertionError(f"MODEL_EGRESS_REQUESTS_NOT_AUDITED: {verified_requests}")

        report = {
            "status": "passed",
            "model_id": model_id,
            "profile_source": "temporary_test_override",
            "context_window": 32_000,
            "compaction_limit": 24_000,
            "turn_count": turn_count,
            "compaction_event_sequences": kinds,
            "compaction_metrics": compaction_metrics,
            "original_message_count": original_message_count,
            "checkpointed_compactions": len(completed),
            "verified_model_requests": verified_requests,
            "summary_contents_logged": False,
        }
        output = Path(__file__).resolve().parent / "results" / "context-compaction-live"
        output.mkdir(parents=True, exist_ok=True)
        report_path = output / "report.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        markdown = [
            "# Bear 上下文压缩真实模型验收",
            "",
            "- 结果：通过",
            f"- 模型：`{model_id}`",
            "- profile 来源：临时验收配置（不代表服务商实际窗口）",
            "- 测试窗口 / 压缩阈值：32,000 / 24,000 tokens",
            f"- 对话轮数 / 本地原始消息数：{turn_count} / {original_message_count}",
            f"- 通过路径出口守卫的模型请求：{verified_requests}",
            f"- 成功保存 checkpoint 的压缩次数：{len(completed)}",
            "- 摘要正文和提示词未写入报告。",
            "",
            "## 压缩记录",
            "",
            "| 次数 | 触发原因 | 压缩前 tokens | 压缩后 tokens | 终态 |",
            "| ---: | --- | ---: | ---: | --- |",
        ]
        for index, item in enumerate(compaction_metrics, 1):
            before = item["tokens_before"]
            after = item["tokens_after"] if item["tokens_after"] is not None else "未压缩"
            markdown.append(
                f"| {index} | {item['trigger_reason']} | {before} | {after} | {item['final_state']} |"
            )
        markdown.extend([
            "",
            "该验收使用短窗口强制触发摘要，确认真实模型摘要、路径出口检查、原始历史保留和 checkpoint 关联可用；它没有向服务发送接近 1M tokens 的请求。",
            "",
        ])
        (output / "report.md").write_text("\n".join(markdown), encoding="utf-8")
        print(json.dumps({**report, "report": str(report_path)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
