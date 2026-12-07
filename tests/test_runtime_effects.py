import tempfile
import unittest
from pathlib import Path
from backend.runtime.effects import active_operation, file_change
from backend.runtime.history_store import HistoryStore
from backend.tools.copy_files import copy_files
from backend.tools.move_files import move_files
from backend.tools.rename_file import rename_file
from backend.runtime.undo_service import get_restore_preview
from backend.tools.delete_files import delete_files
from backend.runtime.vault_service import rename_no_replace


class FileEffectTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.store = HistoryStore(self.root / 'history.db')
        session = self.store.begin_conversation()
        self.operation, _ = self.store.begin_operation(session, 'test', 'call')
        self.token = active_operation.set((self.store, self.operation))
        self.source = self.root / 'source.txt'
        self.source.write_text('original', encoding='utf-8')
        self.target = self.root / 'target'
        self.target.mkdir()

    def tearDown(self):
        active_operation.reset(self.token)
        self.store.close()
        self.directory.cleanup()

    def test_real_copy_move_rename_capture_local_evidence(self):
        copied = copy_files.invoke({'sources': [str(self.source)], 'target_dir': str(self.target)})
        self.assertEqual(copied.success_count, 1)
        dest = self.target / self.source.name
        renamed = rename_file.invoke({'path': str(dest), 'new_name': 'renamed.txt'})
        self.assertTrue(renamed.success)
        moved = move_files.invoke({'sources': [str(self.target / 'renamed.txt')],
                                  'target_dir': str(self.root)})
        self.assertEqual(moved.success_count, 1)
        finished = [e for e in self.store.events(self.operation) if e['kind'] == 'effect_succeeded']
        self.assertEqual(len(finished), 3)
        self.assertIn('sha256', finished[0]['payload']['evidence']['after'])
        self.assertTrue(finished[0]['payload']['evidence']['undoable'])
        self.assertNotIn('sha256', copied.model_dump_json())

    def test_overwrite_archives_old_target_before_copy(self):
        dest = self.target / self.source.name
        dest.write_text('human work', encoding='utf-8')
        result = copy_files.invoke({'sources': [str(self.source)], 'target_dir': str(self.target),
                                    'on_conflict': 'overwrite'})
        self.assertEqual(result.success_count, 1)
        self.assertEqual(dest.read_text(encoding='utf-8'), 'original')
        archived = list((self.store.path.parent / 'vault').iterdir())
        self.assertEqual(archived[0].read_text(encoding='utf-8'), 'human work')
        self.assertEqual(self.source.read_text(encoding='utf-8'), 'original')

    def test_mutation_then_error_remains_unknown_even_after_tool_terminal(self):
        def interrupted():
            self.source.write_text('changed', encoding='utf-8')
            raise OSError('injected')
        with self.assertRaises(OSError):
            file_change('injected', self.source, self.target / 'copy.txt', interrupted)
        self.store.append(self.operation, 'failed', {})
        self.assertEqual(len(self.store.unfinished()), 1)

    def test_copy_preview_detects_same_size_edit_even_with_original_mtime(self):
        import os
        copy_files.invoke({'sources': [str(self.source)], 'target_dir': str(self.target)})
        dest = self.target / self.source.name
        self.assertEqual(get_restore_preview(self.store, self.operation)['items'][0]['status'], 'clean')
        timestamp = dest.stat().st_mtime_ns
        dest.write_text('modified', encoding='utf-8')
        os.utime(dest, ns=(timestamp, timestamp))
        preview = get_restore_preview(self.store, self.operation)
        self.assertEqual(preview['items'][0]['reason'], 'COPY_CONTENT_CHANGED')
        self.assertFalse(preview['executable'])
        self.assertEqual(dest.read_text(encoding='utf-8'), 'modified')

    def test_move_preview_preserves_edits_and_detects_occupied_original(self):
        move_files.invoke({'sources': [str(self.source)], 'target_dir': str(self.target)})
        dest = self.target / self.source.name
        dest.write_text('human added content', encoding='utf-8')
        self.assertEqual(get_restore_preview(self.store, self.operation)['items'][0]['status'], 'compatible')
        self.source.write_text('new human file', encoding='utf-8')
        preview = get_restore_preview(self.store, self.operation)
        self.assertEqual(preview['items'][0]['reason'], 'ORIGINAL_PATH_OCCUPIED')
        self.assertEqual(dest.read_text(encoding='utf-8'), 'human added content')

    def test_nonpermanent_delete_archives_and_preview_blocks_occupied_path(self):
        result = delete_files.invoke({'sources': [str(self.source)]})
        self.assertEqual(result.success_count, 1)
        self.assertFalse(self.source.exists())
        preview = get_restore_preview(self.store, self.operation)
        item = preview['items'][0]
        self.assertEqual(item['reason'], 'VAULT_VERIFIED')
        archived = Path(item['after_path'])
        self.assertEqual(archived.read_text(encoding='utf-8'), 'original')
        self.source.write_text('human file', encoding='utf-8')
        self.assertEqual(get_restore_preview(self.store, self.operation)['items'][0]['reason'],
                         'ORIGINAL_PATH_OCCUPIED')
        self.assertEqual(self.source.read_text(encoding='utf-8'), 'human file')

    def test_corrupt_vault_never_reports_clean(self):
        delete_files.invoke({'sources': [str(self.source)]})
        item = get_restore_preview(self.store, self.operation)['items'][0]
        Path(item['after_path']).write_text('corrupt', encoding='utf-8')
        self.assertEqual(get_restore_preview(self.store, self.operation)['items'][0]['reason'],
                         'VAULT_CONTENT_CHANGED')

    def test_no_replace_primitive_preserves_existing_destination(self):
        occupied = self.target / 'occupied.txt'
        occupied.write_text('human file', encoding='utf-8')
        with self.assertRaises(OSError):
            rename_no_replace(self.source, occupied)
        self.assertEqual(occupied.read_text(encoding='utf-8'), 'human file')
        self.assertTrue(self.source.exists())

    def test_vault_on_other_volume_refuses_before_mutating_source(self):
        from unittest.mock import patch
        from backend.runtime.effects import fingerprint
        from backend.runtime.vault_service import archive_deleted_file
        evidence = fingerprint(self.source, content=True)
        evidence['device'] += 1
        with patch('backend.runtime.vault_service.fingerprint', return_value=evidence):
            with self.assertRaises(OSError):
                archive_deleted_file(self.source)
        self.assertEqual(self.source.read_text(encoding='utf-8'), 'original')


if __name__ == '__main__':
    unittest.main()
