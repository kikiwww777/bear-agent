from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from backend.middleware.ContextCompactionMiddleware import ContextCompactionMiddleware
from backend.middleware.ContextCompactionMiddleware import BEAR_SUMMARY_PROMPT
from backend.privacy.egress import ModelEgressGuard
from backend.privacy.model_tools import _session
from backend.privacy.virtual_paths import VirtualPathRegistry
from backend.runtime.context_budget import ModelContextProfile
from backend.runtime.context_budget import ContextBudgetService
from backend.runtime.effects import active_turn_id
from backend.runtime.history_store import HistoryStore
from deepagents.backends.protocol import FileDownloadResponse, WriteResult


class MemoryBackend:
    artifacts_root = "/"

    def __init__(self):
        self.files = {}

    def download_files(self, paths):
        return [FileDownloadResponse(path, self.files.get(path),
                                     None if path in self.files else "file_not_found")
                for path in paths]

    def write(self, path, content):
        self.files[path] = content.encode("utf-8")
        return WriteResult(path=path)

    def edit(self, path, _old, content):
        return self.write(path, content)


def test_bear_summary_prompt_has_no_framework_local_archive_path():
    assert "/conversation_history/" not in BEAR_SUMMARY_PROMPT
    assert "read_file" not in BEAR_SUMMARY_PROMPT
    assert "get_conversation_messages" in BEAR_SUMMARY_PROMPT


def test_cutoff_never_splits_assistant_tool_call_from_tool_result():
    model = FakeListChatModel(responses=[], profile={"max_input_tokens": 10_000})
    profile = ModelContextProfile(
        model_id="boundary-test", context_window=10_000, max_context_window=None,
        auto_compact_token_limit=None, effective_context_window_percent=95,
        output_reserve_tokens=0, token_counter="test", source="test",
    )
    middleware = ContextCompactionMiddleware(
        model=model, backend=MemoryBackend(), profile=profile, keep_messages=3)
    messages = [
        HumanMessage(content="old request"),
        AIMessage(content="", tool_calls=[{
            "name": "search_files", "args": {"query": "*.pdf"}, "id": "call-1",
        }]),
        ToolMessage(content="search results", tool_call_id="call-1"),
        HumanMessage(content="follow-up"),
        AIMessage(content="done"),
    ]

    cutoff = middleware._determine_cutoff_index(messages)
    summarized, preserved = middleware._partition_messages(messages, cutoff)
    for group in (summarized, preserved):
        calls = {call["id"] for message in group if isinstance(message, AIMessage)
                 for call in message.tool_calls}
        results = {message.tool_call_id for message in group if isinstance(message, ToolMessage)}
        assert calls == results


def test_compaction_uses_model_budget_and_persists_summary(tmp_path):
    session = "compact-session"
    store = HistoryStore(tmp_path / "runtime.db")
    conversation = store.begin_conversation(session)
    turn = store.begin_turn(conversation, model_id="fake-256", context_profile={
        "model_id": "fake-256", "context_window": 256,
    })
    model = FakeListChatModel(
        responses=["Goal: finish the current task. Completed: reviewed earlier details."],
        profile={"max_input_tokens": 256},
    )
    profile = ModelContextProfile(
        model_id="fake-256", context_window=256, max_context_window=None,
        auto_compact_token_limit=None, effective_context_window_percent=95,
        output_reserve_tokens=0, token_counter="test", source="test",
    )
    middleware = ContextCompactionMiddleware(
        model=model,
        backend=MemoryBackend(),
        profile=profile,
        history_store=store,
        privacy_guard=ModelEgressGuard(VirtualPathRegistry()),
        keep_messages=2,
    )
    messages = [HumanMessage(content=f"Earlier detail {i}: " + ("x" * 120))
                for i in range(8)]
    request = ModelRequest(
        model=model,
        messages=messages,
        state={"messages": messages},
        model_settings={},
    )
    received = {}

    def handler(compacted_request):
        received["messages"] = compacted_request.messages
        return ModelResponse(result=[AIMessage(content="continued")])

    session_token = _session.set(session)
    turn_token = active_turn_id.set(turn)
    try:
        response = middleware.wrap_model_call(request, handler)
    finally:
        active_turn_id.reset(turn_token)
        _session.reset(session_token)

    assert isinstance(response, ExtendedModelResponse)
    assert isinstance(response.command, Command)
    assert len(received["messages"]) < len(messages)
    assert "Goal: finish the current task." in received["messages"][0].content
    events = store.list_compactions(conversation)[0]["events"]
    assert [event["kind"] for event in events] == ["started", "summary_installed"]
    completed = events[-1]["payload"]
    assert completed["tokens_after"] < events[0]["payload"]["tokens_before"]
    assert completed["archive_ref"].startswith("/conversation_history/")
    assert "C:\\" not in str(completed["summary_message"])
    store.close()


def test_model_switch_recomputes_budget_before_request(tmp_path):
    session = "model-switch-session"
    store = HistoryStore(tmp_path / "runtime.db")
    conversation = store.begin_conversation(session)
    turn = store.begin_turn(conversation, model_id="small-model")
    small_model = FakeListChatModel(responses=[], profile={"max_input_tokens": 256})
    large_model = FakeListChatModel(responses=[], profile={"max_input_tokens": 10_000})
    small_profile = ModelContextProfile(
        model_id="small-model", context_window=256, max_context_window=None,
        auto_compact_token_limit=None, effective_context_window_percent=95,
        output_reserve_tokens=0, token_counter="test", source="test",
    )
    middleware = ContextCompactionMiddleware(
        model=small_model,
        backend=MemoryBackend(),
        profile=small_profile,
        history_store=store,
        keep_messages=2,
    )
    messages = [HumanMessage(content=f"Detail {i}: " + ("x" * 120))
                for i in range(8)]
    request = ModelRequest(
        model=large_model,
        messages=messages,
        state={"messages": messages},
        model_settings={},
    )
    session_token = _session.set(session)
    turn_token = active_turn_id.set(turn)
    try:
        response = middleware.wrap_model_call(
            request, lambda _request: ModelResponse(result=[AIMessage(content="ok")]))
    finally:
        active_turn_id.reset(turn_token)
        _session.reset(session_token)

    assert response.result[0].content == "ok"
    assert store.list_compactions(conversation) == []
    store.close()


def test_same_model_does_not_switch_middleware_when_profile_source_changes():
    original = FakeListChatModel(responses=[], profile=None)
    profile = ContextBudgetService.for_model(original)
    configured_model = ContextBudgetService.apply(original, profile)
    middleware = ContextCompactionMiddleware(
        model=configured_model,
        backend=MemoryBackend(),
        profile=profile,
    )
    request = ModelRequest(
        model=configured_model,
        messages=[HumanMessage(content="continue")],
        state={"messages": [HumanMessage(content="continue")]},
        model_settings={},
    )

    selected, routed = middleware._request_for_current_model(request)

    assert selected is middleware
    assert routed is request
    assert middleware._model_variants == {}
