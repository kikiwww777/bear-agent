from backend.runtime.history_store import HistoryStore


def test_history_survives_restart_and_unknown_is_not_replayed(tmp_path):
    path = tmp_path / 'history.db'
    store = HistoryStore(path)
    session = store.begin_conversation()
    operation, created = store.begin_operation(session, 'move_files', 'call-1')
    assert created
    effect = store.begin_effect(operation, 'move', 'private-local-path', 'destination')
    store.close()
    store = HistoryStore(path)
    assert store.unfinished()[0]['id'] == operation
    assert store.begin_operation(session, 'move_files', 'call-1') == (operation, False)
    store.append(operation, 'partial', {'completed': 1, 'unknown': 1})
    assert store.unfinished()[0]['id'] == operation
    store.finish_effect(operation, effect, 'failed', {'reason': 'not_executed'})
    assert store.unfinished() == []
    assert [e['sequence'] for e in store.events(operation)] == [1, 2, 3, 4]
    store.close()


def test_distinct_connections_share_idempotency(tmp_path):
    path = tmp_path / 'history.db'
    first, second = HistoryStore(path), HistoryStore(path)
    session = first.begin_conversation()
    operation, _ = first.begin_operation(session, 'copy_files', 'unique')
    assert second.begin_operation(session, 'copy_files', 'unique') == (operation, False)
    second.append(operation, 'succeeded', {})
    assert first.unfinished() == []
    first.close()
    second.close()
