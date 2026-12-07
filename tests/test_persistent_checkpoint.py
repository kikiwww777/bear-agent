import sqlite3

import pytest


def test_sqlite_checkpoint_restores_thread_after_reopen(tmp_path):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from langgraph.graph import END, START, MessagesState, StateGraph

    def respond(_state):
        return {'messages': [AIMessage(content='ack')]}

    builder = StateGraph(MessagesState)
    builder.add_node('respond', respond)
    builder.add_edge(START, 'respond')
    builder.add_edge('respond', END)
    path = tmp_path / 'checkpoints.sqlite'
    config = {'configurable': {'thread_id': 'chat-1'}}

    first_connection = sqlite3.connect(path, check_same_thread=False)
    serde = JsonPlusSerializer(allowed_msgpack_modules=None)
    first = SqliteSaver(first_connection, serde=serde)
    first.setup()
    builder.compile(checkpointer=first).invoke(
        {'messages': [HumanMessage(content='first')]}, config)
    first_connection.close()

    second_connection = sqlite3.connect(path, check_same_thread=False)
    second = SqliteSaver(second_connection, serde=serde)
    state = builder.compile(checkpointer=second).get_state(config)
    assert [message.content for message in state.values['messages']] == ['first', 'ack']
    builder.compile(checkpointer=second).invoke(
        {'messages': [HumanMessage(content='second')]}, config)
    state = builder.compile(checkpointer=second).get_state(config)
    assert [message.content for message in state.values['messages']] == [
        'first', 'ack', 'second', 'ack']
    second_connection.close()


def test_compacted_context_and_history_ledger_survive_reopen(tmp_path):
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.graph import END, START, MessagesState, StateGraph

    from backend.runtime.checkpoint_store import CheckpointStore
    from backend.runtime.history_store import HistoryStore

    def respond(_state):
        return {"messages": [AIMessage(content="ack")]}

    builder = StateGraph(MessagesState)
    builder.add_node("respond", respond)
    builder.add_edge(START, "respond")
    builder.add_edge("respond", END)
    path = tmp_path / "runtime.sqlite"
    conversation = "compact-chat"
    config = {"configurable": {"thread_id": conversation}}

    history = HistoryStore(path)
    checkpoint_store = CheckpointStore(path)
    turn = history.begin_turn(conversation, model_id="test-model", context_profile={
        "context_window": 16_000, "compaction_limit": 14_400,
    })
    original_messages = [
        HumanMessage(content="original request and earlier details"),
        AIMessage(content="earlier response"),
        HumanMessage(content="recent request"),
    ]
    for message in original_messages:
        role = "assistant" if message.type == "ai" else "user"
        history.append_message(conversation, turn, role, message.content)

    compaction = history.begin_compaction(
        conversation, turn_id=turn, model_id="test-model",
        profile={"context_window": 16_000}, tokens_before=15_000,
        trigger_reason="threshold")
    summary = HumanMessage(content="Summary: continue the file organization task.")
    history.finish_compaction(compaction, "summary_installed", {
        "cutoff_message_id": "original-message-2",
        "summary_message": summary.model_dump(mode="json"),
    })
    compiled = builder.compile(checkpointer=checkpoint_store.checkpointer)
    compiled.invoke({"messages": [summary, original_messages[-1]]}, config)
    checkpoint_ref = compiled.get_state(config).config["configurable"]["checkpoint_id"]
    history.finish_turn(turn, "completed", checkpoint_ref=checkpoint_ref)
    checkpoint_store.close()
    history.close()

    reopened_history = HistoryStore(path)
    reopened_checkpoint_store = CheckpointStore(path)
    try:
        resumed = builder.compile(checkpointer=reopened_checkpoint_store.checkpointer)
        state = resumed.get_state(config)
        assert [message.content for message in state.values["messages"]] == [
            summary.content, original_messages[-1].content, "ack"]
        assert reopened_history.list_turns(conversation)[0]["checkpoint_ref"] == checkpoint_ref
        assert reopened_history.list_turns(conversation)[0]["compacted_through_message_id"] == (
            "original-message-2")
        assert [event["kind"] for event in reopened_history.list_compactions(conversation)[0]["events"]] == [
            "started", "summary_installed", "completed"]
        assert [message["content"] for message in reopened_history.list_messages(conversation)["items"]] == [
            message.content for message in original_messages]

        resumed.invoke({"messages": [HumanMessage(content="continue")]}, config)
        resumed_state = resumed.get_state(config)
        assert [message.content for message in resumed_state.values["messages"]][-5:] == [
            summary.content, original_messages[-1].content, "ack", "continue", "ack"]
    finally:
        reopened_checkpoint_store.close()
        reopened_history.close()
