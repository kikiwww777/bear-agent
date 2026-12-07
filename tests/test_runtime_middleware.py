"""Runnable without pytest: python -m unittest test_runtime_middleware."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock
from langchain_core.messages import ToolMessage
from backend.runtime.history_store import HistoryStore
from backend.middleware.OperationHistoryMiddleware import OperationHistoryMiddleware


class HistoryMiddlewareTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = HistoryStore(Path(self.directory.name) / 'history.db')
        self.middleware = OperationHistoryMiddleware(self.store)
        self.config = patch('backend.middleware.OperationHistoryMiddleware.get_config',
                            return_value={'configurable': {'thread_id': 'session'}})
        self.config.start()
        self.request = SimpleNamespace(tool_call={'name': 'copy_files', 'id': 'call-1'})

    def tearDown(self):
        self.config.stop()
        self.store.close()
        self.directory.cleanup()

    def test_duplicate_never_executes_handler(self):
        handler = Mock(return_value=ToolMessage(content='{"success_count":1,"fail_count":0}',
                                               tool_call_id='call-1'))
        self.middleware.wrap_tool_call(self.request, handler)
        duplicate = self.middleware.wrap_tool_call(self.request, handler)
        self.assertEqual(handler.call_count, 1)
        self.assertEqual(duplicate.status, 'error')
        self.assertEqual(self.store.unfinished(), [])

    def test_exception_remains_unknown_and_is_not_retried(self):
        handler = Mock(side_effect=OSError('private path must not be returned'))
        with self.assertRaises(OSError):
            self.middleware.wrap_tool_call(self.request, handler)
        unknown = self.store.unfinished()
        self.assertEqual(len(unknown), 1)
        events = self.store.events(unknown[0]['id'])
        self.assertEqual(events[-1]['payload'], {'error_type': 'OSError'})
        self.middleware.wrap_tool_call(self.request, handler)
        self.assertEqual(handler.call_count, 1)

    def test_partial_result_is_recorded(self):
        result = ToolMessage(content='{"success_count":1,"fail_count":1}', tool_call_id='call-1')
        self.middleware.wrap_tool_call(self.request, lambda _: result)
        operation = self.store.db.execute('SELECT id FROM operations').fetchone()[0]
        self.assertEqual(self.store.events(operation)[-1]['kind'], 'partial')


if __name__ == '__main__':
    unittest.main()
