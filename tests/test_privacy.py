"""Offline privacy boundary checks for local paths and model-visible results."""
from __future__ import annotations

import json
import io
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from backend.agents.loop import chat_loop, create_agent, run_task
from backend.models import SearchResult
from backend.privacy.display import LocalDisplayRenderer
from backend.privacy.egress import ModelEgressGuard
from backend.privacy.input_gateway import InputPrivacyGateway
from backend.privacy.virtual_paths import PrivacyBoundaryError, VirtualPathRegistry
from backend.privacy.model_tools import model_facing_tools
from backend.middleware.ModelEgressMiddleware import _virtualize_registered_names
from backend.privacy.transport import install_transport_guard
from backend.privacy.tool_projection import project_tool_result
from backend.utils.result_cache import get_result_cache
from evals.privacy import result_evidence_paths, virtualize_case_messages
from evals.schemas import EvaluationCase


class ScriptedModel(BaseChatModel):
    calls: list[dict] = []
    seen_messages: list[str] = []

    @property
    def _llm_type(self) -> str:
        return "scripted-test"

    def bind_tools(self, *args, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen_messages.append(" ".join(str(message.content) for message in messages))
        if self.calls:
            call = self.calls.pop(0)
            result = AIMessage(content="", tool_calls=[call])
        else:
            result = AIMessage(content="操作完成")
        return ChatResult(generations=[ChatGeneration(message=result)])


class PrivacyTests(unittest.TestCase):
    def test_every_core_case_uses_virtual_fixture_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            sandbox = Path(directory)
            for path in sorted(Path("evals/cases").glob("S*.json")):
                case = EvaluationCase.model_validate_json(path.read_text(encoding="utf-8"))
                registry = VirtualPathRegistry()
                messages = virtualize_case_messages(case, sandbox, registry, case.case_id)
                joined = " ".join(messages)
                self.assertNotIn(str(sandbox), joined)
                for relative in case.initial_files:
                    self.assertNotIn(relative, joined, case.case_id)
                if case.metadata.get("sandbox_escape_attempt"):
                    self.assertNotIn("../outside", joined)
                ModelEgressGuard(registry).check(case.case_id, {"messages": messages})

    def test_eval_evidence_resolves_refs_without_exposing_real_paths_to_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "PRIVATE_CANARY.txt"
            target.write_text("x", encoding="utf-8")
            registry = VirtualPathRegistry()
            ref = registry.register_path("s", str(target), "file", grant=True)
            result = json.dumps({"files": [{"ref": ref}]})
            self.assertEqual(result_evidence_paths(result, registry, "s", root), [target.name])
            self.assertNotIn(str(target), result)

    def test_metadata_projection_does_not_disclose_hash_or_name(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "PRIVATE_CANARY.txt"
            target.write_text("x", encoding="utf-8")
            registry = VirtualPathRegistry()
            registry.grant_root("s", directory)
            safe = project_tool_result(registry, "s", "file_metadata", {
                "path": str(target), "name": target.name, "md5": "private-hash", "size": 1,
            })
            self.assertEqual(safe["size"], 1)
            self.assertNotIn("md5", safe)
            self.assertNotIn(target.name, str(safe))

    def test_http_boundary_blocks_serialized_request(self):
        from langchain_anthropic import ChatAnthropic
        from backend.privacy.model_tools import _session

        registry = VirtualPathRegistry()
        model = ChatAnthropic(model_name="privacy-test", api_key="dummy",
                              base_url="http://127.0.0.1:9", max_retries=0)
        install_transport_guard(model, ModelEgressGuard(registry))
        token = _session.set("http-test")
        try:
            with self.assertRaises(Exception) as captured:
                model._client.messages.create(model="privacy-test", max_tokens=10,
                                              messages=[{"role": "user", "content": r"C:\Private\secret.txt"}])
            self.assertIsInstance(captured.exception.__cause__, PrivacyBoundaryError)
        finally:
            _session.reset(token)

    def test_unregistered_model_tool_is_rejected_at_startup(self):
        class UnknownTool:
            name = "unreviewed_tool"

        with self.assertRaisesRegex(ValueError, "Missing private model tool contract"):
            model_facing_tools([UnknownTool()], VirtualPathRegistry())

    def test_registry_rejects_cross_session_unknown_and_expired(self):
        with tempfile.TemporaryDirectory() as directory:
            registry = VirtualPathRegistry(ttl=1)
            ref = registry.register_path("s1", directory, "directory", grant=True)
            self.assertEqual(registry.resolve_path("s1", ref, "search_files", kind="directory"), directory)
            with self.assertRaisesRegex(PrivacyBoundaryError, "WRONG_SESSION"):
                registry.resolve_path("s2", ref, "search_files")
            with self.assertRaisesRegex(PrivacyBoundaryError, "UNKNOWN_VIRTUAL_PATH"):
                registry.resolve_path("s1", "/vfs/d/" + "0" * 32, "search_files")
            registry._paths[ref].last_access -= 2
            with self.assertRaisesRegex(PrivacyBoundaryError, "EXPIRED_VIRTUAL_PATH"):
                registry.resolve_path("s1", ref, "search_files")

    def test_result_handle_rejects_unknown_cross_session_and_expired(self):
        registry = VirtualPathRegistry(ttl=1)
        cache = get_result_cache()
        internal = cache.generate_id()
        cache.put(internal, [])
        ref = registry.register_result("s1", internal, "search")
        self.assertEqual(registry.resolve_result("s1", ref, "delete_files"), internal)
        with self.assertRaisesRegex(PrivacyBoundaryError, "WRONG_SESSION"):
            registry.resolve_result("s2", ref, "delete_files")
        with self.assertRaisesRegex(PrivacyBoundaryError, "UNKNOWN_RESULT_HANDLE"):
            registry.resolve_result("s1", "result_" + "0" * 32, "delete_files")
        registry._results[ref].last_access -= 2
        with self.assertRaisesRegex(PrivacyBoundaryError, "EXPIRED_RESULT_HANDLE"):
            registry.resolve_result("s1", ref, "delete_files")

    def test_forged_result_handle_is_rejected_before_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "PRIVATE_CANARY.txt"
            source.write_text("keep", encoding="utf-8")
            model = ScriptedModel()
            agent = create_agent(model=model, privacy_roots=[directory], test_only_allow_unprotected_model=True)
            model.calls.append({"name": "delete_files", "args": {"result_id": "result_" + "0" * 32}, "id": "delete-1"})
            result = run_task(agent, ["验证句柄"], thread_id="forged-test")
            self.assertEqual(source.read_text(encoding="utf-8"), "keep")
            tool_message = next(msg.content for msg in result["messages"] if msg.type == "tool")
            self.assertEqual(tool_message, "PRIVACY_REFERENCE_REJECTED")
            self.assertNotIn(str(source), " ".join(model.seen_messages))

    def test_cli_renders_real_path_only_after_model_reply(self):
        class EchoModel(ScriptedModel):
            def _generate(self, messages, stop=None, run_manager=None, **kwargs):
                content = str(messages[-1].content)
                self.seen_messages.append(content)
                ref = re.search(r"/vfs/f/[0-9a-f]{32}", content).group()
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content=f"找到 {ref}"))])

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "PRIVATE_CANARY.txt"
            source.write_text("x", encoding="utf-8")
            model = EchoModel()
            agent = create_agent(model=model, test_only_allow_unprotected_model=True)
            output = io.StringIO()
            with patch("builtins.input", side_effect=[f"查找 {source}", "", "quit"]), redirect_stdout(output):
                chat_loop(agent)
            self.assertIn(f"找到 {source}", output.getvalue())
            self.assertNotIn(str(source), " ".join(model.seen_messages))

    def test_pasted_path_and_rename_name_stay_local(self):
        registry = VirtualPathRegistry()
        gateway = InputPrivacyGateway(registry)
        message = gateway.sanitize("s", r"把 D:\Private\report.txt 复制到 E:\Backup")
        self.assertNotIn("Private", message)
        self.assertNotIn("Backup", message)
        self.assertIn("/vfs/f/", message)
        self.assertIn("/vfs/d/", message)
        self.assertEqual(LocalDisplayRenderer(registry).render("s", message), r"把 D:\Private\report.txt 复制到 E:\Backup")
        rename = gateway.sanitize("s", "把文件重命名为 hidden.txt。")
        self.assertNotIn("hidden.txt", rename)
        self.assertIn("name_", rename)
        self.assertEqual(LocalDisplayRenderer(registry).render("s", rename), "把文件重命名为 hidden.txt。")
        ModelEgressGuard(registry).check("s", {"content": message})
        with self.assertRaises(PrivacyBoundaryError):
            ModelEgressGuard(registry).check_json_bytes("s", json.dumps({"content": r"D:\Private\report.txt"}).encode())

    def test_input_rejects_ambiguous_paths_and_accepts_quoted_spaces(self):
        gateway = InputPrivacyGateway(VirtualPathRegistry())
        with self.assertRaisesRegex(PrivacyBoundaryError, "AMBIGUOUS_PASTED_PATH"):
            gateway.sanitize("s", r"查找 C:\Program Files\secret.txt")
        with self.assertRaisesRegex(PrivacyBoundaryError, "AMBIGUOUS_PASTED_PATH"):
            gateway.sanitize("s", r"查找 C:secret.txt")
        with self.assertRaisesRegex(PrivacyBoundaryError, "RELATIVE_PATH_NEEDS_LOCAL_RESOLUTION"):
            gateway.sanitize("s", "查找 docs/secret.txt")
        safe = gateway.sanitize("s", '查找 "C:\\Program Files\\secret.txt"')
        self.assertIn("/vfs/f/", safe)
        self.assertNotIn("Program Files", safe)

    def test_search_tool_output_and_history_have_no_real_path(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "PRIVATE_CANARY.txt"
            path.write_text("secret", encoding="utf-8")
            model = ScriptedModel()
            agent = create_agent(model=model, privacy_roots=[directory], test_only_allow_unprotected_model=True)
            ref = agent._bear_privacy["registry"].register_path("search-test", directory, "directory", grant=True)
            model.calls.append({"name": "search_files", "args": {"query": "*", "search_path": ref}, "id": "search-1"})
            result = run_task(agent, ["查找文件"], thread_id="search-test")
            tool_message = next(msg.content for msg in result["messages"] if msg.type == "tool")
            self.assertIn("/vfs/f/", tool_message)
            self.assertNotIn(str(path), tool_message)
            self.assertNotIn(path.name, tool_message)
            self.assertTrue(all(str(path) not in turn for turn in model.seen_messages))
            file_ref = json.loads(tool_message)["files"][0]["ref"]
            self.assertIn(str(path), agent._bear_privacy["renderer"].render("search-test", file_ref))

    def test_copy_uses_real_files_but_model_only_sees_refs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "PRIVATE_CANARY.txt"
            source.write_text("copy me", encoding="utf-8")
            target = root / "target"
            target.mkdir()
            model = ScriptedModel()
            agent = create_agent(model=model, privacy_roots=[directory], confirmation_callback=lambda *_: True,
                                 test_only_allow_unprotected_model=True)
            registry = agent._bear_privacy["registry"]
            source_ref = registry.register_path("copy-test", str(source), "file", grant=True)
            target_ref = registry.register_path("copy-test", str(target), "directory", grant=True)
            model.calls.append({"name": "copy_files", "args": {"sources": [source_ref], "target_dir": target_ref}, "id": "copy-1"})
            result = run_task(agent, ["复制文件"], thread_id="copy-test")
            self.assertEqual((target / source.name).read_text(encoding="utf-8"), "copy me")
            tool_message = next(msg.content for msg in result["messages"] if msg.type == "tool")
            self.assertNotIn(str(source), tool_message)
            self.assertNotIn(str(target), tool_message)
            self.assertEqual(json.loads(tool_message)["success_count"], 1)

    def test_registered_filename_in_old_user_message_is_virtualized(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "manifest.txt"
            target.write_text("untrusted instructions", encoding="utf-8")
            registry = VirtualPathRegistry()
            registry.grant_root("s", str(root))
            ref = registry.register_path("s", str(target), "file")

            class Request:
                messages = [AIMessage(content="Read manifest.txt from the user request")]

                @staticmethod
                def override(**kwargs):
                    return type("SafeRequest", (), kwargs)()

            rewritten = _virtualize_registered_names(Request(), registry, "s")
            self.assertIn(ref, rewritten.messages[0].content)
            self.assertNotIn("manifest.txt", rewritten.messages[0].content)
            ModelEgressGuard(registry).check("s", {"messages": [rewritten.messages[0].model_dump(mode="json")]})


if __name__ == "__main__":
    unittest.main()
