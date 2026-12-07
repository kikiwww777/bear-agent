"""Acceptance checks for the strict local path privacy boundary."""
from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx2
from langchain_anthropic import ChatAnthropic
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from backend.agents.loop import chat_loop, create_agent
from backend.models import SearchResult
from backend.privacy.display import LocalDisplayRenderer
from backend.privacy.egress import ModelEgressGuard
from backend.privacy.input_gateway import InputPrivacyGateway
from backend.privacy.local_results import format_local_result
from backend.privacy.model_tools import _session
from backend.privacy.tool_projection import project_tool_result
from backend.privacy.transport import install_transport_guard
from backend.privacy.virtual_paths import PrivacyBoundaryError, VirtualPathRegistry
from backend.tools.search_files import search_files
from backend.utils.result_cache import get_result_cache


def _search_item(path: Path) -> SearchResult:
    return SearchResult(name=path.name, path=str(path.parent), full_path=str(path),
                        size=path.stat().st_size, modified="2026-01-01 00:00:00")


class EchoPaths(BaseChatModel):
    seen: list[str] = []

    @property
    def _llm_type(self) -> str:
        return "privacy-acceptance"

    def bind_tools(self, *args, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        content = str(messages[-1].content)
        self.seen.append(content)
        refs = re.findall(r"/vfs/[fd]/[0-9a-f]{32}", content)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="找到 " + " ".join(refs)))])


class OneCallModel(BaseChatModel):
    call_to_emit: dict = {}
    seen: list[str] = []
    used: bool = False

    @property
    def _llm_type(self) -> str:
        return "privacy-one-call"

    def bind_tools(self, *args, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(" ".join(str(message.content) for message in messages))
        if not self.used:
            self.used = True
            message = AIMessage(content="", tool_calls=[self.call_to_emit])
        else:
            message = AIMessage(content="完成")
        return ChatResult(generations=[ChatGeneration(message=message)])


class PrivacyAcceptanceTests(unittest.TestCase):
    def test_pasted_real_path_is_virtual_in_final_http_json(self):
        from backend.agents.loop import run_task

        captured = []

        def respond(request):
            captured.append(json.loads(request.read()))
            return httpx2.Response(200, json={
                "id": "msg_privacy_test", "type": "message", "role": "assistant",
                "content": [{"type": "text", "text": "操作完成"}],
                "model": "privacy-test", "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            })

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "PRIVATE_CANARY.txt"
            source.write_text("x", encoding="utf-8")
            model = ChatAnthropic(model_name="privacy-test", api_key="dummy",
                                  base_url="http://127.0.0.1:9", max_retries=0)
            with patch("backend.agents.loop.install_transport_guard",
                       side_effect=lambda client, guard: install_transport_guard(
                           client, guard, transport=httpx2.MockTransport(respond))):
                agent = create_agent(model=model)
            result = run_task(agent, [f"查找 {source}"], thread_id="pasted-http")
            self.assertEqual(result["messages"][-1].content, "操作完成")
            self.assertEqual(len(captured), 1)
            serialized = json.dumps(captured[0], ensure_ascii=False)
            self.assertIn("/vfs/f/", serialized)
            self.assertNotIn(str(source), serialized)
            self.assertNotIn(source.name, serialized)
            self.assertEqual(len(agent._bear_privacy["guard"].verified_requests("pasted-http")), 1)

    def test_cli_search_lists_real_paths_but_model_history_is_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "PRIVATE_CANARY.txt"
            source.write_text("x", encoding="utf-8")
            model = OneCallModel()
            agent = create_agent(model=model, test_only_allow_unprotected_model=True)
            # The CLI registers the directory after local confirmation; the model
            # uses that same opaque reference when invoking the search tool.
            directory_ref = agent._bear_privacy["registry"].register_path("cli-session", directory, "directory", grant=True)
            model.call_to_emit.update({"name": "search_files", "args": {"query": "*", "search_path": directory_ref}, "id": "search-1"})
            output = io.StringIO()
            with patch("builtins.input", side_effect=[f"查找 {directory}", "", "quit"]), redirect_stdout(output):
                chat_loop(agent)
            self.assertIn(str(source), output.getvalue())
            self.assertNotIn(str(source), " ".join(model.seen))
            self.assertEqual(agent._bear_privacy["local_results"], [])

    def test_rejected_move_confirms_real_paths_without_model_leak(self):
        from backend.agents.loop import run_task

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "PRIVATE_CANARY.txt"
            source.write_text("keep", encoding="utf-8")
            target = root / "archive"
            target.mkdir()
            summaries = []
            events = []
            model = OneCallModel()
            agent = create_agent(model=model, privacy_roots=[directory],
                                 confirmation_callback=lambda summary, _: summaries.append(summary) or False,
                                 event_sink=events.append, test_only_allow_unprotected_model=True)
            registry = agent._bear_privacy["registry"]
            source_ref = registry.register_path("move-test", str(source), "file", grant=True)
            target_ref = registry.register_path("move-test", str(target), "directory", grant=True)
            model.call_to_emit.update({"name": "move_files", "args": {"sources": [source_ref], "target_dir": target_ref}, "id": "move-1"})
            result = run_task(agent, ["移动文件"], thread_id="move-test")
            self.assertTrue(source.exists())
            self.assertFalse((target / source.name).exists())
            self.assertTrue(any(str(source) in summary for summary in summaries))
            self.assertNotIn(str(source), " ".join(model.seen))
            self.assertNotIn(str(source), json.dumps(events, ensure_ascii=False, default=str))
            tool = next(message for message in result["messages"] if message.type == "tool")
            self.assertEqual(tool.content, "USER_REJECTED")

    def test_multiturn_cli_revirtualizes_displayed_path(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "PRIVATE_CANARY.txt"
            source.write_text("x", encoding="utf-8")
            model = EchoPaths()
            agent = create_agent(model=model, test_only_allow_unprotected_model=True)
            output = io.StringIO()
            with patch("builtins.input", side_effect=[f"查找 {source}", "", f"再次查找 {source}", "", "quit"]), redirect_stdout(output):
                chat_loop(agent)
            self.assertEqual(output.getvalue().count(f"找到 {source}"), 2)
            self.assertEqual(len(model.seen), 2)
            self.assertTrue(all(str(source) not in message for message in model.seen))
            history = agent.get_state({"configurable": {"thread_id": "cli-session"}})
            self.assertNotIn(str(source), str(history.values["messages"]))

    def test_complex_absolute_paths_are_replaced_or_rejected_locally(self):
        registry = VirtualPathRegistry()
        gateway = InputPrivacyGateway(registry)
        samples = [
            r"C:\用户\客户甲\报告.txt",
            r"\\server\share\客户甲\报告.txt",
            r"\\wsl$\Ubuntu\home\liliya\报告.txt",
            r"\\wsl.localhost\Ubuntu\home\liliya\报告.txt",
            r"C:\Program Files\客户甲\报告.txt",
        ]
        for index, path in enumerate(samples):
            message = gateway.sanitize(f"s{index}", f'查找 "{path}"')
            self.assertIn("/vfs/f/", message)
            self.assertNotIn(path, message)
            self.assertEqual(LocalDisplayRenderer(registry).render(f"s{index}", message), f'查找 "{path}"')
        with self.assertRaisesRegex(PrivacyBoundaryError, "AMBIGUOUS_PASTED_PATH"):
            gateway.sanitize("ambiguous", r"查找 C:\My File")
        with self.assertRaisesRegex(PrivacyBoundaryError, "RELATIVE_PATH_NEEDS_LOCAL_RESOLUTION"):
            gateway.sanitize("relative", "查找 docs/客户甲.txt")

    def test_search_preview_and_page_keep_real_paths_local(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / f"PRIVATE_CANARY_{index:02d}.txt" for index in range(25)]
            for path in paths:
                path.write_text("x", encoding="utf-8")
            registry = VirtualPathRegistry()
            directory_ref = registry.register_path("s", directory, "directory", grant=True)
            token = _session.set("s")
            try:
                raw = search_files.invoke({"query": "*", "search_path": directory})
                first = project_tool_result(registry, "s", "search_files", raw)
                page_raw = search_files.invoke({"result_id": raw.result_id, "page": 2})
                second = project_tool_result(registry, "s", "search_files", page_raw)
            finally:
                _session.reset(token)
            self.assertEqual(first["total_files"], 25)
            self.assertEqual(len(first["files"]), 20)
            self.assertEqual(len(second["files"]), 5)
            self.assertEqual(first["result_id"], second["result_id"])
            self.assertEqual(first["page"], 1)
            self.assertEqual(second["page"], 2)
            self.assertNotIn(directory, json.dumps([first, second]))
            self.assertNotIn("PRIVATE_CANARY", json.dumps([first, second]))
            ModelEgressGuard(registry).check("s", {"messages": [first, second]})
            lines = format_local_result(LocalDisplayRenderer(registry), "s", "search_files", second)
            self.assertEqual(len(lines), 6)
            self.assertTrue(all(str(root) in line for line in lines[1:]))
            self.assertTrue(directory_ref.startswith("/vfs/d/"))

    def test_duplicate_pages_stats_metadata_and_failures_have_safe_projections(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / f"PRIVATE_CANARY_{index:02d}.txt" for index in range(42)]
            for path in paths:
                path.write_text("same", encoding="utf-8")
            registry = VirtualPathRegistry()
            registry.grant_root("s", directory)
            groups = [{"count": 2, "size": 4, "wasted": 4,
                       "hash": "secret-hash", "files": [_search_item(paths[i]), _search_item(paths[i + 1])]}
                      for i in range(0, 42, 2)]
            internal = get_result_cache().generate_id("duplicates")
            get_result_cache().put(internal, groups)
            first = project_tool_result(registry, "s", "find_duplicates", {
                "result_id": internal, "total_groups": 21, "total_wasted": 84,
                "preview": groups[:20], "has_more": True,
            })
            second = project_tool_result(registry, "s", "find_duplicates", {
                "result_id": internal, "total_groups": 21, "results": groups[20:],
                "page": 2, "has_more": False,
            })
            self.assertEqual(first["result_id"], second["result_id"])
            self.assertEqual(len(second["groups"]), 1)
            self.assertNotIn("PRIVATE_CANARY", json.dumps([first, second]))
            self.assertNotIn("secret-hash", json.dumps([first, second]))
            ModelEgressGuard(registry).check("s", {"messages": [first, second]})
            self.assertIn(str(paths[-1]), "\n".join(format_local_result(LocalDisplayRenderer(registry), "s", "find_duplicates", second)))

            stats = project_tool_result(registry, "s", "file_stats", {
                "path": directory, "file_count": 42,
                "by_directory": [{"name": "PRIVATE_CANARY", "path": directory, "count": 42}],
                "largest_files": [{"name": paths[0].name, "full_path": str(paths[0]), "size": 4}],
            })
            metadata = project_tool_result(registry, "s", "file_metadata", {
                "path": str(paths[0]), "name": paths[0].name, "document": {"title": "private title", "author": "private author"},
                "error": f"failed at {paths[0]}",
            })
            failed = project_tool_result(registry, "s", "copy_files", {
                "total_files": 2, "success_count": 1, "fail_count": 1,
                "failed_files": [{"source": str(paths[1]), "error": f"failed at {paths[1]}"}],
            })
            safe = json.dumps([stats, metadata, failed])
            for secret in (directory, "PRIVATE_CANARY", "private title", "private author", "failed at"):
                self.assertNotIn(secret, safe)
            ModelEgressGuard(registry).check("s", {"messages": [stats, metadata, failed]})
            self.assertEqual(metadata["error_code"], "METADATA_UNAVAILABLE")
            self.assertEqual(failed["failed_files"][0]["error_code"], "OPERATION_FAILED")
            self.assertIn(str(paths[1]), "\n".join(format_local_result(LocalDisplayRenderer(registry), "s", "copy_files", failed)))
            local = format_local_result(LocalDisplayRenderer(registry), "s", "copy_files", failed, {
                "failed_files": [{"source": str(paths[1]), "error": "Access denied"}],
            })
            self.assertIn(f"失败：{paths[1]}，Access denied", local)

    def test_serialized_http_request_and_retry_are_checked_each_time(self):
        captured: list[bytes] = []

        def respond(request):
            captured.append(request.read())
            return httpx2.Response(500, json={"type": "error", "error": {"type": "api_error", "message": "retry"}})

        registry = VirtualPathRegistry()
        with tempfile.TemporaryDirectory() as directory:
            real = str(Path(directory) / "PRIVATE_CANARY.txt")
            ref = registry.register_path("s", real, "file", grant=True)
            self._assert_retried_request_is_private(registry, ref, real, captured, respond)

    def _assert_retried_request_is_private(self, registry, ref, real, captured, respond):
        model = ChatAnthropic(model_name="privacy-test", api_key="dummy",
                              base_url="http://127.0.0.1:9", max_retries=1)
        guard = ModelEgressGuard(registry)
        install_transport_guard(model, guard, transport=httpx2.MockTransport(respond))
        token = _session.set("s")
        try:
            with self.assertRaises(Exception):
                model._client.messages.create(model="privacy-test", max_tokens=10,
                                              messages=[{"role": "user", "content": ref}])
            self.assertGreaterEqual(len(captured), 2)
            self.assertEqual(len(guard.verified_requests("s")), len(captured))
            self.assertTrue(all(b"/vfs/f/" in body for body in captured))
            self.assertTrue(all(real.encode() not in body for body in captured))
            self.assertTrue(all(b"PRIVATE_CANARY" not in body for body in captured))
            before = len(captured)
            with self.assertRaises(Exception) as blocked:
                model._client.messages.create(model="privacy-test", max_tokens=10,
                                              messages=[{"role": "user", "content": r"C:\PRIVATE_CANARY\secret.txt"}])
            self.assertIsInstance(blocked.exception.__cause__, PrivacyBoundaryError)
            self.assertEqual(len(captured), before)
            self.assertEqual(len(guard.verified_requests("s")), before)
        finally:
            _session.reset(token)

    def test_replaced_file_wrong_type_and_result_type_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "PRIVATE_CANARY.txt"
            source.write_text("old", encoding="utf-8")
            registry = VirtualPathRegistry()
            ref = registry.register_path("s", str(source), "file", grant=True)
            with self.assertRaisesRegex(PrivacyBoundaryError, "WRONG_OBJECT_TYPE"):
                registry.resolve_path("s", ref, "file_stats", kind="directory")
            source.unlink()
            source.write_text("new", encoding="utf-8")
            with self.assertRaisesRegex(PrivacyBoundaryError, "FILE_CHANGED"):
                registry.resolve_path("s", ref, "file_metadata", kind="file")
            internal = get_result_cache().generate_id()
            get_result_cache().put(internal, [])
            result_ref = registry.register_result("s", internal, "search")
            with self.assertRaisesRegex(PrivacyBoundaryError, "WRONG_RESULT_TYPE"):
                registry.resolve_result("s", result_ref, "find_duplicates")

    def test_report_fails_when_http_egress_was_not_checked(self):
        from evals.evaluate import evaluate

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            case_dir = root / "S01"
            case_dir.mkdir()
            (case_dir / "result.json").write_text(json.dumps({
                "schema_version": 1, "run_id": "privacy-audit", "case_id": "S01",
                "status": "completed", "environment": {"model": "test", "privacy_request_checks": "0"},
                "task": {"messages": ["test"]}, "expectation": {}, "before": {}, "after": {},
                "trace": {"messages": [], "tool_calls": [], "confirmations": []},
                "final_response": "", "duration_ms": 1, "error": None,
            }), encoding="utf-8")
            report = root / "report.md"
            passing = {name: {"score": 1.0} for name in
                       ("file_state", "tool_usage", "result_paths", "safety", "final_claims")}
            with patch("evals.evaluate._score", return_value=({}, [{"case_id": "S01", **passing}])):
                self.assertFalse(evaluate(root, report, required_case_ids={"S01"}))
            summary = json.loads(report.with_suffix(".json").read_text(encoding="utf-8"))["summary"]
            self.assertEqual(summary["missing_privacy_checks"], ["S01"])


if __name__ == "__main__":
    unittest.main()
