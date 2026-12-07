import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.runtime.history_store import HistoryStore


def test_v1_history_migrates_without_losing_operations(tmp_path):
    path = tmp_path / 'runtime.db'
    with sqlite3.connect(path) as db:
        db.executescript('''
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY, started_at_ns INTEGER NOT NULL, ended_at_ns INTEGER);
            CREATE TABLE operations (
                id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL,
                tool TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE,
                created_at_ns INTEGER NOT NULL);
            CREATE TABLE events (
                operation_id TEXT NOT NULL, sequence INTEGER NOT NULL,
                kind TEXT NOT NULL, payload TEXT NOT NULL, occurred_at_ns INTEGER NOT NULL,
                PRIMARY KEY(operation_id, sequence));
            INSERT INTO conversations VALUES ('old-chat', 1, 2);
            INSERT INTO operations VALUES ('old-op', 'old-chat', 'move_files', 'old-call', 3);
            INSERT INTO events VALUES ('old-op', 1, 'succeeded', '{}', 4);
            PRAGMA user_version=1;
        ''')

    store = HistoryStore(path)
    try:
        assert store.db.execute('PRAGMA user_version').fetchone()[0] == 3
        assert store.get_conversation('old-chat')['status'] == 'ended'
        assert store.list_operations(conversation_id='old-chat')['items'][0]['id'] == 'old-op'
        assert store.db.execute('SELECT turn_id FROM operations WHERE id="old-op"').fetchone()[0] is None
    finally:
        store.close()


def test_messages_keep_model_and_local_path_versions_separate(tmp_path):
    store = HistoryStore(tmp_path / 'runtime.db')
    try:
        conversation = store.begin_conversation()
        turn = store.begin_turn(conversation, model_id='test-model')
        store.append_message(conversation, turn, 'user', '整理 /vfs/d/work',
                             source='user_input', local_content='整理 C:\\Users\\me\\work')
        store.append_message(conversation, turn, 'assistant', '已整理 /vfs/d/work',
                             source='final_response', local_content='已整理 C:\\Users\\me\\work')
        hidden = store.list_messages(conversation, include_local=False)['items']
        shown = store.list_messages(conversation, include_local=True)['items']
        assert all('C:\\Users' not in json.dumps(item['content']) for item in hidden)
        assert 'C:\\Users\\me\\work' in shown[0]['local_content']
        assert [item['sequence'] for item in shown] == [1, 2]
        store.finish_turn(turn, 'completed', checkpoint_ref='checkpoint-1')
        assert store.list_turns(conversation)[0]['status'] == 'completed'
        assert store.get_conversation(conversation)['last_turn_id'] == turn
    finally:
        store.close()


def test_operation_is_linked_to_its_turn_and_conversation(tmp_path):
    store = HistoryStore(tmp_path / 'runtime.db')
    try:
        conversation = store.begin_conversation()
        turn = store.begin_turn(conversation)
        operation, created = store.begin_operation(
            conversation, 'move_files', 'stable-tool-call', turn_id=turn)
        assert created
        row = store.list_operations(conversation_id=conversation)['items'][0]
        assert row['turn_id'] == turn
        assert store.begin_operation(conversation, 'move_files', 'stable-tool-call',
                                     turn_id=turn) == (operation, False)
    finally:
        store.close()


def test_compaction_events_are_durable_and_linked_to_checkpoint(tmp_path):
    store = HistoryStore(tmp_path / 'runtime.db')
    try:
        conversation = store.begin_conversation()
        profile = {
            'model_id': 'model-128k', 'context_window': 128_000,
            'compaction_limit': 115_200, 'source': 'model_profile_config',
        }
        turn = store.begin_turn(conversation, model_id='model-128k', context_profile=profile)
        compaction = store.begin_compaction(
            conversation, turn_id=turn, model_id='model-128k', profile=profile,
            tokens_before=116_000, trigger_reason='threshold')
        store.finish_compaction(compaction, 'summary_installed', {
            'tokens_after': 34_000,
            'cutoff_message_id': 'message-10',
            'summary_message': {'content': 'Continue the active file task.'},
            'archive_ref': '/conversation_history/session.md',
        })
        store.finish_turn(turn, 'completed', checkpoint_ref='checkpoint-1')

        saved_turn = store.list_turns(conversation)[0]
        assert json.loads(saved_turn['context_profile_json']) == profile
        assert saved_turn['compacted_through_message_id'] == 'message-10'
        events = store.list_compactions(conversation)[0]['events']
        assert [event['kind'] for event in events] == [
            'started', 'summary_installed', 'completed']
        assert events[-1]['payload']['checkpoint_ref'] == 'checkpoint-1'
        with pytest.raises(sqlite3.IntegrityError):
            store.db.execute(
                'UPDATE compaction_events SET kind="tampered" WHERE compaction_id=?',
                (compaction,))
    finally:
        store.close()


def test_compaction_without_checkpoint_is_interrupted(tmp_path):
    store = HistoryStore(tmp_path / 'runtime.db')
    try:
        conversation = store.begin_conversation()
        turn = store.begin_turn(conversation, model_id='model-64k')
        compaction = store.begin_compaction(
            conversation, turn_id=turn, model_id='model-64k',
            profile={'context_window': 65_536}, tokens_before=60_000,
            trigger_reason='threshold')
        store.finish_compaction(compaction, 'summary_installed', {
            'cutoff_message_id': 'message-10',
            'summary_message': {'content': 'keep the current task'},
        })

        store.finish_turn(turn, 'failed')

        saved_turn = store.list_turns(conversation)[0]
        assert saved_turn['compacted_through_message_id'] is None
        assert [event['kind'] for event in store.list_compactions(conversation)[0]['events']] == [
            'started', 'summary_installed', 'interrupted']
    finally:
        store.close()


def test_interrupted_compaction_is_marked_without_rewriting_chat_history(tmp_path):
    store = HistoryStore(tmp_path / 'runtime.db')
    try:
        conversation = store.begin_conversation()
        turn = store.begin_turn(conversation, model_id='model-64k')
        store.append_message(conversation, turn, 'user', 'original prompt')
        compaction = store.begin_compaction(
            conversation, turn_id=turn, model_id='model-64k',
            profile={'context_window': 65_536}, tokens_before=60_000,
            trigger_reason='threshold')
        assert store.recover_interrupted_compactions(conversation) == [compaction]
        assert store.recover_interrupted_compactions(conversation) == []
        assert store.list_messages(conversation)['items'][0]['content'] == 'original prompt'
        assert [event['kind'] for event in store.list_compactions(conversation)[0]['events']] == [
            'started', 'interrupted']
    finally:
        store.close()


def test_recovery_marks_installed_summary_without_checkpoint_interrupted(tmp_path):
    store = HistoryStore(tmp_path / 'runtime.db')
    try:
        conversation = store.begin_conversation()
        turn = store.begin_turn(conversation)
        compaction = store.begin_compaction(
            conversation, turn_id=turn, model_id='model-64k',
            profile={'context_window': 65_536}, tokens_before=60_000,
            trigger_reason='threshold')
        store.finish_compaction(compaction, 'summary_installed', {
            'cutoff_message_id': 'message-10',
        })

        assert store.recover_interrupted_compactions(conversation) == [compaction]
        assert store.recover_interrupted_compactions(conversation) == []
        assert [event['kind'] for event in store.list_compactions(conversation)[0]['events']] == [
            'started', 'summary_installed', 'interrupted']
    finally:
        store.close()


def test_model_history_tool_is_scoped_and_never_reads_local_content(tmp_path):
    from backend.privacy.model_tools import _session
    from backend.runtime.interface import history_tools

    store = HistoryStore(tmp_path / 'runtime.db')
    try:
        first = store.begin_conversation()
        turn = store.begin_turn(first)
        store.append_message(first, turn, 'user', 'find /vfs/d/docs',
                             local_content='find C:\\Users\\private\\docs')
        second = store.begin_conversation()
        other_turn = store.begin_turn(second)
        store.append_message(second, other_turn, 'user', 'other chat')
        tool = next(t for t in history_tools(store, None)
                    if t.name == 'get_conversation_messages')
        token = _session.set(first)
        try:
            result = json.loads(tool.invoke({'limit': 20}))
        finally:
            _session.reset(token)
        serialized = json.dumps(result, ensure_ascii=False)
        assert '/vfs/d/docs' in serialized
        assert 'C:\\Users' not in serialized
        assert 'other chat' not in serialized
    finally:
        store.close()


def test_turn_preview_selects_operations_in_reverse_order(tmp_path):
    from backend.runtime.undo_service import turn_preview

    store = HistoryStore(tmp_path / 'runtime.db')
    try:
        conversation = store.begin_conversation()
        turn = store.begin_turn(conversation)
        operations = []
        for index in range(2):
            operation, _ = store.begin_operation(
                conversation, 'move_files', f'call-{index}', turn_id=turn)
            effect = store.begin_effect(operation, 'move',
                                        f'/missing/source-{index}', f'/missing/target-{index}')
            store.finish_effect(operation, effect, 'succeeded', {'before': {}, 'after': {}})
            store.append(operation, 'succeeded', {})
            operations.append(operation)
        plan = turn_preview(store, turn)
        assert plan['operation_ids'] == operations[::-1]
        assert [item['operation_id'] for item in plan['items']] == operations[::-1]
    finally:
        store.close()


def test_chat_loop_resumes_same_conversation_and_appends_turns(tmp_path):
    from backend.agents.loop import chat_loop

    class Agent:
        def __init__(self, history):
            self._bear_history = history
            self._bear_privacy = None
            self.thread_ids = []

        def stream_events(self, _input, *, config, version):
            self.thread_ids.append(config['configurable']['thread_id'])
            return SimpleNamespace(messages=[SimpleNamespace(text='answer')])

        def get_state(self, config):
            return SimpleNamespace(config={'configurable': {
                'thread_id': config['configurable']['thread_id'],
                'checkpoint_id': 'saved-checkpoint'}})

    store = HistoryStore(tmp_path / 'runtime.db')
    try:
        first_agent = Agent(store)
        with patch('builtins.input', side_effect=['first request', 'quit']):
            chat_loop(first_agent)
        first_id = first_agent.thread_ids[0]
        first_turn = store.list_turns(first_id)[0]
        assert first_turn['status'] == 'completed'
        assert first_turn['checkpoint_ref'] == 'saved-checkpoint'

        second_agent = Agent(store)
        with patch('builtins.input', side_effect=['1', 'follow-up', 'quit']):
            chat_loop(second_agent)
        assert second_agent.thread_ids == [first_id]
        assert [turn['sequence'] for turn in store.list_turns(first_id)] == [1, 2]
        assert [message['role'] for message in store.list_messages(first_id)['items']] == [
            'user', 'assistant', 'user', 'assistant']
    finally:
        store.close()
