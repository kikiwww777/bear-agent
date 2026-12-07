import os
import tempfile
import unittest
from pathlib import Path
from backend.runtime.effects import active_operation
from backend.runtime.history_store import HistoryStore
from backend.runtime.undo_service import execute_undo, get_restore_preview
from backend.tools.delete_files import delete_files
from backend.tools.move_files import move_files
from backend.tools.copy_files import copy_files
from backend.tools.rename_file import rename_file
from backend.runtime.undo_service import restore_conversation, conversation_preview


@unittest.skipUnless(os.name == 'nt', 'Windows handle primitive')
class UndoTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = HistoryStore(self.root / 'runtime' / 'history.db')
        session = self.store.begin_conversation()
        self.session = session
        self.operation, _ = self.store.begin_operation(session, 'test', 'call')
        self.token = active_operation.set((self.store, self.operation))
        self.source = self.root / 'source.txt'
        self.source.write_text('original', encoding='utf-8')

    def tearDown(self):
        active_operation.reset(self.token)
        self.store.close()
        self.temp.cleanup()

    def validate(self, source, target):
        return source.is_relative_to(self.root) and target.is_relative_to(self.root)

    def test_deleted_file_restores_once(self):
        delete_files.invoke({'sources': [str(self.source)]})
        self.store.append(self.operation, 'succeeded', {})
        result = execute_undo(self.store, self.operation, confirm=lambda p: True, validate=self.validate)
        self.assertEqual(result['restored'], 1)
        self.assertEqual(self.source.read_text(encoding='utf-8'), 'original')
        self.assertEqual(get_restore_preview(self.store, self.operation)['items'][0]['reason'], 'ALREADY_UNDONE')
        with self.assertRaises(ValueError):
            execute_undo(self.store, self.operation, confirm=lambda p: True, validate=self.validate)

    def test_move_undo_preserves_human_edit(self):
        target = self.root / 'target'
        target.mkdir()
        move_files.invoke({'sources': [str(self.source)], 'target_dir': str(target)})
        (target / self.source.name).write_text('human new content', encoding='utf-8')
        execute_undo(self.store, self.operation, confirm=lambda p: True, validate=self.validate)
        self.assertEqual(self.source.read_text(encoding='utf-8'), 'human new content')

    def test_file_created_during_confirmation_is_preserved(self):
        delete_files.invoke({'sources': [str(self.source)]})
        def confirm(preview):
            self.source.write_text('human file', encoding='utf-8')
            return True
        with self.assertRaises(ValueError):
            execute_undo(self.store, self.operation, confirm=confirm, validate=self.validate)
        self.assertEqual(self.source.read_text(encoding='utf-8'), 'human file')

    def test_copy_undo_and_overwrite_undo_restore_original_target(self):
        target = self.root / 'target'
        target.mkdir()
        destination = target / self.source.name
        destination.write_text('old target', encoding='utf-8')
        copy_files.invoke({'sources': [str(self.source)], 'target_dir': str(target), 'on_conflict': 'overwrite'})
        self.assertEqual(destination.read_text(encoding='utf-8'), 'original')
        result = execute_undo(self.store, self.operation, confirm=lambda p: True, validate=self.validate)
        self.assertEqual(result['restored'], 2)
        self.assertEqual(destination.read_text(encoding='utf-8'), 'old target')
        self.assertTrue(self.source.exists())
        vault = self.store.path.parent / 'vault'
        self.assertFalse(vault.exists() and list(vault.iterdir()))

    def test_chained_conversation_move_then_rename(self):
        target = self.root / 'target'
        target.mkdir()
        move_files.invoke({'sources': [str(self.source)], 'target_dir': str(target)})
        self.store.append(self.operation, 'succeeded', {})
        active_operation.reset(self.token)
        second, _ = self.store.begin_operation(self.session, 'rename_file', 'rename')
        self.token = active_operation.set((self.store, second))
        rename_file.invoke({'path': str(target / self.source.name), 'new_name': 'renamed.txt'})
        self.store.append(second, 'succeeded', {})
        self.store.end_conversation(self.session)
        preview = conversation_preview(self.store, self.session)
        self.assertTrue(preview['executable'], preview)
        restore_conversation(self.store, self.session, confirm=lambda p: True, validate=self.validate)
        self.assertEqual(self.source.read_text(encoding='utf-8'), 'original')
        self.assertFalse((target / 'renamed.txt').exists())

    def test_permission_undo_removes_new_explicit_rule(self):
        from unittest.mock import patch
        from backend.utils import path_permissions
        from backend.tools.set_path_permission import set_path_permission
        import json
        with patch.object(path_permissions, '_CONFIG_FILE', self.root / 'permissions.json'):
            set_path_permission.invoke({'path': str(self.source), 'permission': 'READ_ONLY'})
            execute_undo(self.store, self.operation, confirm=lambda p: True, validate=self.validate)
            self.assertEqual(json.loads((self.root / 'permissions.json').read_text()), {})
        path_permissions.load_permissions()

    def test_live_writer_blocks_restore(self):
        target = self.root / 'target'
        target.mkdir()
        move_files.invoke({'sources': [str(self.source)], 'target_dir': str(target)})
        with (target / self.source.name).open('a') as writer:
            with self.assertRaises(OSError):
                execute_undo(self.store, self.operation, confirm=lambda p: True, validate=self.validate)
        self.assertFalse(self.source.exists())


if __name__ == '__main__':
    unittest.main()
