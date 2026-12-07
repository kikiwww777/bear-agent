"""Privacy, local UI, concurrent mutation and complete compensation regressions."""
import json
import os
from pathlib import Path
from unittest.mock import patch
import pytest
from backend.runtime.effects import active_operation
from backend.runtime.history_store import HistoryStore
from backend.runtime.interface import history_tools, boundary_validator, local_command
from backend.runtime.undo_service import execute_undo, get_restore_preview
from backend.tools.copy_files import copy_files
from backend.tools.move_files import move_files
from backend.tools.rename_file import rename_file
from backend.tools.set_path_permission import set_path_permission
from backend.privacy.virtual_paths import VirtualPathRegistry
from backend.privacy.model_tools import _session


@pytest.fixture
def runtime(tmp_path):
    store = HistoryStore(tmp_path / 'runtime' / 'history.db')
    session = store.begin_conversation()
    operation, _ = store.begin_operation(session, 'test', 'unique')
    token = active_operation.set((store, operation))
    source = tmp_path / 'private.txt'
    source.write_text('original', encoding='utf-8')
    target = tmp_path / 'target'
    target.mkdir()
    try:
        yield store, session, operation, source, target
    finally:
        active_operation.reset(token)
        store.close()


def test_model_history_never_reveals_real_path_and_rejects_old_authority(runtime):
    store, session, operation, source, target = runtime
    copy_files.invoke({'sources': [str(source)], 'target_dir': str(target)})
    registry = VirtualPathRegistry()
    tools = {tool.name: tool for tool in history_tools(store, {'registry': registry})}
    token = _session.set(session)
    try:
        detail = tools['get_operation_detail'].invoke({'operation_id': operation})
        assert str(source) not in detail and str(target) not in detail
        assert json.loads(detail)['items'][0]['restricted']
        registry.grant_root(session, str(source.parent))
        detail = tools['get_operation_detail'].invoke({'operation_id': operation})
        assert '/vfs/' in detail and str(source) not in detail
    finally:
        _session.reset(token)


@pytest.mark.skipif(os.name != 'nt', reason='Windows compensation primitive')
def test_overwrite_then_edit_blocks_entire_undo(runtime):
    store, session, operation, source, target = runtime
    destination = target / source.name
    destination.write_text('old target', encoding='utf-8')
    copy_files.invoke({'sources': [str(source)], 'target_dir': str(target), 'on_conflict': 'overwrite'})
    destination.write_text('human edit', encoding='utf-8')
    with pytest.raises(ValueError):
        execute_undo(store, operation, confirm=lambda p: True,
                     validate=lambda s, t: True)
    assert destination.read_text(encoding='utf-8') == 'human edit'
    assert any(p.read_text(encoding='utf-8') == 'old target' for p in (store.path.parent / 'vault').iterdir())


@pytest.mark.skipif(os.name != 'nt', reason='Windows compensation primitive')
def test_move_overwrite_restores_both_locations(runtime):
    store, session, operation, source, target = runtime
    destination = target / source.name
    destination.write_text('old target', encoding='utf-8')
    move_files.invoke({'sources': [str(source)], 'target_dir': str(target), 'on_conflict': 'overwrite'})
    execute_undo(store, operation, confirm=lambda p: True, validate=lambda s, t: True)
    assert source.read_text(encoding='utf-8') == 'original'
    assert destination.read_text(encoding='utf-8') == 'old target'


@pytest.mark.skipif(os.name != 'nt', reason='Windows compensation primitive')
def test_created_target_directories_are_undone(runtime):
    store, session, operation, source, target = runtime
    destination = target / 'new' / 'nested'
    copy_files.invoke({'sources': [str(source)], 'target_dir': str(destination)})
    assert get_restore_preview(store, operation)['executable']
    execute_undo(store, operation, confirm=lambda p: True, validate=lambda s, t: True)
    assert not (target / 'new').exists()
    assert source.exists()


def test_permission_external_edit_blocks_undo(runtime, monkeypatch):
    from backend.utils import path_permissions
    store, session, operation, source, target = runtime
    config = source.parent / 'permissions.json'
    monkeypatch.setattr(path_permissions, '_CONFIG_FILE', config)
    set_path_permission.invoke({'path': str(source), 'permission': 'READ_ONLY'})
    config.write_text('{}', encoding='utf-8')
    assert get_restore_preview(store, operation)['items'][0]['reason'] == 'PERMISSION_CONFIG_CHANGED'
    path_permissions._cache = {}


@pytest.mark.skipif(os.name != 'nt', reason='Windows compensation primitive')
def test_directory_ancestor_cannot_be_swapped_during_restore(runtime):
    from backend.runtime.windows_restore import protected_rename
    from backend.runtime.effects import fingerprint
    store, session, operation, source, target = runtime
    attempts = []
    def validate(s, t):
        try:
            target.rename(target.with_name('hijacked'))
        except OSError:
            attempts.append('blocked')
        return True
    protected_rename(source, target / source.name, fingerprint(source), validate)
    assert attempts == ['blocked']
    assert (target / source.name).exists()


@pytest.mark.skipif(os.name != 'nt', reason='Windows compensation primitive')
def test_local_undo_requires_confirmation(runtime):
    store, session, operation, source, target = runtime
    copy_files.invoke({'sources': [str(source)], 'target_dir': str(target)})
    with patch('builtins.input', return_value='n'):
        assert local_command(store, session, ':undo ' + operation, [str(source.parent)])
    assert (target / source.name).exists()


def test_runtime_storage_is_blocked_and_not_reauthorized(runtime):
    from backend.utils.path_permissions import get_permission
    store, *_ = runtime
    assert get_permission(str(store.path)) == 'BLOCKED'
    with pytest.raises(ValueError):
        VirtualPathRegistry().grant_root('s', str(store.path.parent))


def test_history_events_are_immutable(runtime):
    import sqlite3
    store, session, operation, *_ = runtime
    with pytest.raises(sqlite3.IntegrityError):
        store.db.execute('DELETE FROM events WHERE operation_id=?', (operation,))
    store.db.rollback()


def test_cli_closes_conversation_on_eof(tmp_path, monkeypatch):
    from backend.agents.loop import chat_loop
    store = HistoryStore(tmp_path / 'runtime' / 'history.db')
    class Agent:
        pass
    agent = Agent()
    agent._bear_history = store
    agent._bear_privacy = None
    def eof(_prompt):
        raise EOFError
    monkeypatch.setattr('builtins.input', eof)
    try:
        chat_loop(agent)
        row = store.db.execute('SELECT ended_at_ns FROM conversations').fetchone()
        assert row['ended_at_ns'] is not None
    finally:
        store.close()
