"""Durable local LangGraph checkpoints for user conversations."""
import sqlite3
from pathlib import Path


class CheckpointStore:
    def __init__(self, path):
        self.path = Path(path).resolve()
        from backend.runtime.protection import protect
        protect(self.path.parent)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            from langgraph.checkpoint.sqlite import SqliteSaver
        except ImportError as exc:
            raise RuntimeError(
                'Persistent chat requires langgraph-checkpoint-sqlite; install requirements.txt'
            ) from exc
        self.connection = sqlite3.connect(self.path, check_same_thread=False)
        self.connection.execute('PRAGMA journal_mode=WAL')
        self.connection.execute('PRAGMA synchronous=FULL')
        self.connection.execute('PRAGMA busy_timeout=5000')
        try:
            if self.connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise RuntimeError('CHECKPOINT_INTEGRITY_CHECK_FAILED')
            from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
            serde = JsonPlusSerializer(allowed_msgpack_modules=None)
            self.checkpointer = SqliteSaver(self.connection, serde=serde)
            self.checkpointer.setup()
        except Exception:
            self.connection.close()
            raise

    def close(self):
        self.connection.close()
