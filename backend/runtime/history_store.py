"""Durable append-only operation events, independent of agent checkpoints."""
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path


class HistoryStore:
    def __init__(self, path):
        path = Path(path)
        self.path = path.resolve()
        from backend.runtime.protection import protect
        protect(self.path.parent)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA busy_timeout=5000')
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if version not in (0, 1, 2, 3):
            self.db.close()
            raise ValueError('Unsupported history schema')
        with self.db:
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY, started_at_ns INTEGER NOT NULL,
                    ended_at_ns INTEGER);
                CREATE TABLE IF NOT EXISTS operations (
                    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL
                    REFERENCES conversations(id), tool TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL UNIQUE, created_at_ns INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    operation_id TEXT NOT NULL REFERENCES operations(id),
                    sequence INTEGER NOT NULL, kind TEXT NOT NULL,
                    payload TEXT NOT NULL, occurred_at_ns INTEGER NOT NULL,
                    PRIMARY KEY(operation_id, sequence));
                CREATE INDEX IF NOT EXISTS operations_conversation
                    ON operations(conversation_id, created_at_ns);
                PRAGMA user_version=1;
            ''')
            if version < 2:
                self._migrate_conversation_persistence()
            if version < 3:
                self._migrate_context_compaction()
            self.db.executescript('''
                CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
                    BEGIN SELECT RAISE(ABORT, 'append-only events'); END;
                CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
                    BEGIN SELECT RAISE(ABORT, 'append-only events'); END;
                CREATE TRIGGER IF NOT EXISTS operations_no_update BEFORE UPDATE ON operations
                    BEGIN SELECT RAISE(ABORT, 'immutable operation'); END;
                CREATE TRIGGER IF NOT EXISTS operations_no_delete BEFORE DELETE ON operations
                    BEGIN SELECT RAISE(ABORT, 'immutable operation'); END;
            ''')

    def _migrate_conversation_persistence(self):
        columns = {row['name'] for row in self.db.execute('PRAGMA table_info(conversations)')}
        if 'title' not in columns:
            self.db.execute('ALTER TABLE conversations ADD COLUMN title TEXT')
        if 'status' not in columns:
            self.db.execute("ALTER TABLE conversations ADD COLUMN status TEXT NOT NULL DEFAULT 'ended'")
        if 'updated_at_ns' not in columns:
            self.db.execute('ALTER TABLE conversations ADD COLUMN updated_at_ns INTEGER')
        if 'last_turn_id' not in columns:
            self.db.execute('ALTER TABLE conversations ADD COLUMN last_turn_id TEXT')
        self.db.execute('UPDATE conversations SET updated_at_ns=started_at_ns WHERE updated_at_ns IS NULL')

        operation_columns = {row['name'] for row in self.db.execute('PRAGMA table_info(operations)')}
        if 'turn_id' not in operation_columns:
            self.db.execute('ALTER TABLE operations ADD COLUMN turn_id TEXT')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS turns (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id),
                sequence INTEGER NOT NULL,
                status TEXT NOT NULL,
                started_at_ns INTEGER NOT NULL,
                ended_at_ns INTEGER,
                model_id TEXT,
                checkpoint_ref TEXT,
                compacted_through_message_id TEXT,
                UNIQUE(conversation_id, sequence)
            );
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id),
                turn_id TEXT REFERENCES turns(id),
                sequence INTEGER NOT NULL,
                role TEXT NOT NULL,
                content_json TEXT NOT NULL,
                tool_call_id TEXT,
                created_at_ns INTEGER NOT NULL,
                visibility TEXT NOT NULL DEFAULT 'model_context',
                source TEXT NOT NULL DEFAULT 'agent',
                UNIQUE(conversation_id, sequence)
            );
            CREATE TABLE IF NOT EXISTS local_message_content (
                message_id TEXT PRIMARY KEY REFERENCES messages(id),
                content_json TEXT NOT NULL,
                created_at_ns INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS turns_conversation_sequence
                ON turns(conversation_id, sequence);
            CREATE INDEX IF NOT EXISTS messages_conversation_sequence
                ON messages(conversation_id, sequence);
            CREATE INDEX IF NOT EXISTS messages_turn_sequence
                ON messages(turn_id, sequence);
            CREATE INDEX IF NOT EXISTS operations_turn
                ON operations(turn_id, created_at_ns);
            CREATE TRIGGER IF NOT EXISTS messages_no_update BEFORE UPDATE ON messages
                BEGIN SELECT RAISE(ABORT, 'append-only messages'); END;
            CREATE TRIGGER IF NOT EXISTS messages_no_delete BEFORE DELETE ON messages
                BEGIN SELECT RAISE(ABORT, 'append-only messages'); END;
            CREATE TRIGGER IF NOT EXISTS local_messages_no_update BEFORE UPDATE ON local_message_content
                BEGIN SELECT RAISE(ABORT, 'append-only local message content'); END;
            CREATE TRIGGER IF NOT EXISTS local_messages_no_delete BEFORE DELETE ON local_message_content
                BEGIN SELECT RAISE(ABORT, 'append-only local message content'); END;
            PRAGMA user_version=2;
        ''')

    def _migrate_context_compaction(self):
        turn_columns = {row['name'] for row in self.db.execute('PRAGMA table_info(turns)')}
        if 'context_profile_json' not in turn_columns:
            self.db.execute('ALTER TABLE turns ADD COLUMN context_profile_json TEXT')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS compaction_events (
                compaction_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                conversation_id TEXT NOT NULL REFERENCES conversations(id),
                turn_id TEXT REFERENCES turns(id),
                kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                occurred_at_ns INTEGER NOT NULL,
                PRIMARY KEY(compaction_id, sequence)
            );
            CREATE INDEX IF NOT EXISTS compactions_conversation
                ON compaction_events(conversation_id, occurred_at_ns);
            CREATE INDEX IF NOT EXISTS compactions_turn
                ON compaction_events(turn_id, occurred_at_ns);
            CREATE TRIGGER IF NOT EXISTS compaction_events_no_update BEFORE UPDATE ON compaction_events
                BEGIN SELECT RAISE(ABORT, 'append-only compaction events'); END;
            CREATE TRIGGER IF NOT EXISTS compaction_events_no_delete BEFORE DELETE ON compaction_events
                BEGIN SELECT RAISE(ABORT, 'append-only compaction events'); END;
            PRAGMA user_version=3;
        ''')

    def _append_compaction_event(self, compaction_id, conversation_id, turn_id, kind, payload):
        with self.lock, self.db:
            sequence = self.db.execute(
                'SELECT COALESCE(MAX(sequence), 0)+1 FROM compaction_events WHERE compaction_id=?',
                (compaction_id,)).fetchone()[0]
            self.db.execute('''INSERT INTO compaction_events
                (compaction_id, sequence, conversation_id, turn_id, kind, payload, occurred_at_ns)
                VALUES (?, ?, ?, ?, ?, ?, ?)''',
                (compaction_id, sequence, conversation_id, turn_id, kind,
                 json.dumps(payload, ensure_ascii=False, separators=(',', ':')), time.time_ns()))

    def begin_compaction(self, conversation_id, *, turn_id=None, model_id,
                         profile, tokens_before, trigger_reason):
        if not self.get_conversation(conversation_id):
            raise ValueError('UNKNOWN_CONVERSATION')
        if turn_id and not self.db.execute(
                'SELECT 1 FROM turns WHERE id=? AND conversation_id=?',
                (turn_id, conversation_id)).fetchone():
            raise ValueError('TURN_CONVERSATION_MISMATCH')
        identifier = uuid.uuid4().hex
        self._append_compaction_event(identifier, conversation_id, turn_id, 'started', {
            'model_id': model_id,
            'profile': profile,
            'tokens_before': max(0, int(tokens_before)),
            'trigger_reason': trigger_reason,
        })
        return identifier

    def finish_compaction(self, compaction_id, status, payload):
        if status not in {'summary_installed', 'failed', 'interrupted', 'noop'}:
            raise ValueError('INVALID_COMPACTION_STATUS')
        with self.lock:
            rows = self.db.execute(
                'SELECT conversation_id, turn_id, kind FROM compaction_events '
                'WHERE compaction_id=? ORDER BY sequence DESC LIMIT 1',
                (compaction_id,)).fetchone()
        if not rows or rows['kind'] != 'started':
            raise ValueError('COMPACTION_NOT_RUNNING')
        self._append_compaction_event(
            compaction_id, rows['conversation_id'], rows['turn_id'], status, payload)

    def recover_interrupted_compactions(self, conversation_id):
        with self.lock:
            events = self.db.execute('''SELECT compaction_id, kind, turn_id
                FROM compaction_events WHERE conversation_id=? ORDER BY compaction_id, sequence''',
                (conversation_id,)).fetchall()
        latest = {}
        for event in events:
            latest[event['compaction_id']] = event
        rows = [event for event in latest.values()
                if event['kind'] in {'started', 'summary_installed'}]
        for row in rows:
            self._append_compaction_event(
                row['compaction_id'], conversation_id, row['turn_id'], 'interrupted',
                {'error_type': 'PROCESS_RESTARTED'})
        return [row['compaction_id'] for row in rows]

    def list_compactions(self, conversation_id, *, limit=100):
        limit = max(1, min(int(limit), 500))
        with self.lock:
            ids = self.db.execute('''SELECT compaction_id, MIN(occurred_at_ns) AS started_at_ns
                FROM compaction_events WHERE conversation_id=?
                GROUP BY compaction_id ORDER BY started_at_ns DESC LIMIT ?''',
                (conversation_id, limit)).fetchall()
            result = []
            for item in reversed(ids):
                events = self.db.execute('''SELECT kind, payload, occurred_at_ns
                    FROM compaction_events WHERE compaction_id=? ORDER BY sequence''',
                    (item['compaction_id'],)).fetchall()
                result.append({
                    'compaction_id': item['compaction_id'],
                    'events': [{'kind': event['kind'], 'payload': json.loads(event['payload']),
                                'occurred_at_ns': event['occurred_at_ns']} for event in events],
                })
        return result

    def begin_conversation(self, conversation_id=None):
        identifier = conversation_id or uuid.uuid4().hex
        now = time.time_ns()
        with self.lock, self.db:
            self.db.execute('''INSERT INTO conversations
                (id, started_at_ns, ended_at_ns, status, updated_at_ns)
                VALUES (?, ?, NULL, 'active', ?)
                ON CONFLICT(id) DO UPDATE SET ended_at_ns=NULL, status='active', updated_at_ns=excluded.updated_at_ns''',
                (identifier, now, now))
        return identifier

    def end_conversation(self, identifier):
        now = time.time_ns()
        with self.lock, self.db:
            self.db.execute("UPDATE conversations SET ended_at_ns=?, status=CASE WHEN status='interrupted' THEN status ELSE 'ended' END, updated_at_ns=? WHERE id=?",
                            (now, now, identifier))

    def get_conversation(self, identifier):
        with self.lock:
            row = self.db.execute('SELECT * FROM conversations WHERE id=?', (identifier,)).fetchone()
        return dict(row) if row else None

    def recover_interrupted_turns(self, identifier):
        now = time.time_ns()
        with self.lock, self.db:
            rows = self.db.execute(
                "SELECT id FROM turns WHERE conversation_id=? AND status='running'",
                (identifier,)).fetchall()
            if rows:
                self.db.executemany(
                    "UPDATE turns SET status='interrupted', ended_at_ns=? WHERE id=?",
                    [(now, row['id']) for row in rows])
                self.db.execute(
                    "UPDATE conversations SET status='interrupted', updated_at_ns=? WHERE id=?",
                    (now, identifier))
        return [row['id'] for row in rows]

    def set_conversation_title(self, identifier, title):
        with self.lock, self.db:
            self.db.execute('UPDATE conversations SET title=?, updated_at_ns=? WHERE id=?',
                            (title[:120], time.time_ns(), identifier))

    def list_turns(self, conversation_id, *, limit=100):
        limit = max(1, min(int(limit), 500))
        with self.lock:
            rows = self.db.execute('''SELECT t.*,
                    (SELECT content_json FROM messages m WHERE m.turn_id=t.id AND m.role='user'
                     ORDER BY m.sequence LIMIT 1) AS user_message,
                    (SELECT COUNT(*) FROM operations o WHERE o.turn_id=t.id) AS operation_count
                FROM turns t WHERE t.conversation_id=? ORDER BY t.sequence DESC LIMIT ?''',
                (conversation_id, limit)).fetchall()
        return [dict(row) for row in reversed(rows)]

    def begin_turn(self, conversation_id, *, model_id=None, context_profile=None):
        self.begin_conversation(conversation_id)
        now, identifier = time.time_ns(), uuid.uuid4().hex
        with self.lock, self.db:
            sequence = self.db.execute(
                'SELECT COALESCE(MAX(sequence), 0)+1 FROM turns WHERE conversation_id=?',
                (conversation_id,)).fetchone()[0]
            self.db.execute('''INSERT INTO turns
                (id, conversation_id, sequence, status, started_at_ns, model_id, context_profile_json)
                VALUES (?, ?, ?, 'running', ?, ?, ?)''',
                (identifier, conversation_id, sequence, now, model_id,
                 json.dumps(context_profile, ensure_ascii=False, separators=(',', ':'))
                 if context_profile is not None else None))
            self.db.execute('UPDATE conversations SET updated_at_ns=? WHERE id=?',
                            (now, conversation_id))
        return identifier

    def finish_turn(self, turn_id, status, *, checkpoint_ref=None):
        if status not in {'completed', 'interrupted', 'failed', 'cancelled'}:
            raise ValueError('Invalid turn status')
        now = time.time_ns()
        with self.lock, self.db:
            row = self.db.execute('SELECT conversation_id FROM turns WHERE id=?', (turn_id,)).fetchone()
            if not row:
                raise ValueError('UNKNOWN_TURN')
            self.db.execute('UPDATE turns SET status=?, ended_at_ns=?, checkpoint_ref=? WHERE id=?',
                            (status, now, checkpoint_ref, turn_id))
            self.db.execute('UPDATE conversations SET updated_at_ns=?, last_turn_id=? WHERE id=?',
                            (now, turn_id, row['conversation_id']))
            identifiers = self.db.execute('''SELECT DISTINCT compaction_id
                FROM compaction_events WHERE turn_id=?''', (turn_id,)).fetchall()
            for item in identifiers:
                latest = self.db.execute('''SELECT kind, payload FROM compaction_events
                    WHERE compaction_id=? ORDER BY sequence DESC LIMIT 1''',
                    (item['compaction_id'],)).fetchone()
                if not latest or latest['kind'] != 'summary_installed':
                    continue
                payload = json.loads(latest['payload'])
                if status == 'completed' and checkpoint_ref:
                    self._append_compaction_event(
                        item['compaction_id'], row['conversation_id'], turn_id,
                        'completed', {'checkpoint_ref': checkpoint_ref})
                    if payload.get('cutoff_message_id'):
                        self.db.execute('UPDATE turns SET compacted_through_message_id=? WHERE id=?',
                                        (payload['cutoff_message_id'], turn_id))
                else:
                    self._append_compaction_event(
                        item['compaction_id'], row['conversation_id'], turn_id,
                        'interrupted', {'reason': 'TURN_DID_NOT_PERSIST_CHECKPOINT',
                                        'turn_status': status})

    def append_message(self, conversation_id, turn_id, role, content, *,
                       tool_call_id=None, visibility='model_context', source='agent',
                       local_content=None):
        allowed_visibility = {'model_context', 'user_visible', 'local_only'}
        if visibility not in allowed_visibility:
            raise ValueError('INVALID_MESSAGE_VISIBILITY')
        identifier, now = uuid.uuid4().hex, time.time_ns()
        encoded = json.dumps(content, ensure_ascii=False, separators=(',', ':'))
        local_encoded = (json.dumps(local_content, ensure_ascii=False, separators=(',', ':'))
                         if local_content is not None else None)
        with self.lock, self.db:
            if not self.db.execute('SELECT 1 FROM conversations WHERE id=?',
                                   (conversation_id,)).fetchone():
                raise ValueError('UNKNOWN_CONVERSATION')
            if turn_id and not self.db.execute(
                    'SELECT 1 FROM turns WHERE id=? AND conversation_id=?',
                    (turn_id, conversation_id)).fetchone():
                raise ValueError('TURN_CONVERSATION_MISMATCH')
            sequence = self.db.execute(
                'SELECT COALESCE(MAX(sequence), 0)+1 FROM messages WHERE conversation_id=?',
                (conversation_id,)).fetchone()[0]
            self.db.execute('''INSERT INTO messages
                (id, conversation_id, turn_id, sequence, role, content_json,
                 tool_call_id, created_at_ns, visibility, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (identifier, conversation_id, turn_id, sequence, role, encoded,
                 tool_call_id, now, visibility, source))
            if local_encoded is not None:
                self.db.execute('INSERT INTO local_message_content VALUES (?, ?, ?)',
                                (identifier, local_encoded, now))
            self.db.execute('UPDATE conversations SET updated_at_ns=? WHERE id=?',
                            (now, conversation_id))
        return identifier

    def list_conversations(self, *, limit=20, cursor=None):
        limit = max(1, min(int(limit), 100))
        with self.lock:
            rows = self.db.execute('''SELECT c.*,
                    COALESCE(
                        (SELECT l.content_json FROM messages m JOIN local_message_content l
                         ON l.message_id=m.id WHERE m.conversation_id=c.id AND m.role='user'
                         ORDER BY m.sequence DESC LIMIT 1),
                        (SELECT m.content_json FROM messages m WHERE m.conversation_id=c.id
                         AND m.role='user' ORDER BY m.sequence DESC LIMIT 1)
                    ) AS last_user_message,
                    (SELECT COUNT(*) FROM turns t WHERE t.conversation_id=c.id) AS turn_count
                FROM conversations c
                WHERE (? IS NULL OR (c.updated_at_ns, c.id) <
                    (SELECT updated_at_ns, id FROM conversations WHERE id=?))
                ORDER BY c.updated_at_ns DESC, c.id DESC LIMIT ?''',
                (cursor, cursor, limit + 1)).fetchall()
        return {'items': [dict(row) for row in rows[:limit]],
                'next_cursor': rows[limit - 1]['id'] if len(rows) > limit else None}

    def list_messages(self, conversation_id, *, limit=100, before_sequence=None,
                      include_local=False):
        limit = max(1, min(int(limit), 500))
        with self.lock:
            rows = self.db.execute('''SELECT m.*,
                    CASE WHEN ? THEN l.content_json ELSE NULL END AS local_content_json
                FROM messages m LEFT JOIN local_message_content l ON l.message_id=m.id
                WHERE m.conversation_id=? AND (? IS NULL OR m.sequence < ?)
                ORDER BY m.sequence DESC LIMIT ?''',
                (int(include_local), conversation_id, before_sequence, before_sequence, limit + 1)).fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        result = []
        for row in reversed(rows):
            item = dict(row)
            item['content'] = json.loads(item.pop('content_json'))
            local = item.pop('local_content_json')
            item['local_content'] = json.loads(local) if local else None
            result.append(item)
        return {'items': result,
                'next_cursor': result[0]['sequence'] if has_more else None}

    def begin_operation(self, conversation_id, tool, idempotency_key, *, turn_id=None):
        """Return (id, created); callers must not replay an existing operation."""
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            row = self.db.execute('SELECT id, conversation_id, tool, turn_id FROM operations '
                                  'WHERE idempotency_key=?', (idempotency_key,)).fetchone()
            if row:
                if (row['conversation_id'] != conversation_id or row['tool'] != tool or
                        (turn_id and row['turn_id'] not in (None, turn_id))):
                    raise ValueError('Idempotency key collision')
                return row['id'], False
            identifier = uuid.uuid4().hex
            if turn_id and not self.db.execute('SELECT 1 FROM turns WHERE id=? AND conversation_id=?',
                                               (turn_id, conversation_id)).fetchone():
                raise ValueError('TURN_CONVERSATION_MISMATCH')
            self.db.execute('''INSERT INTO operations
                (id, conversation_id, tool, idempotency_key, created_at_ns, turn_id)
                VALUES (?, ?, ?, ?, ?, ?)''',
                (identifier, conversation_id, tool, idempotency_key, time.time_ns(), turn_id))
            self._append(identifier, 'started', {})
            return identifier, True

    def _append(self, identifier, kind, payload):
        sequence = self.db.execute('SELECT COALESCE(MAX(sequence), 0)+1 FROM events '
                                   'WHERE operation_id=?', (identifier,)).fetchone()[0]
        self.db.execute('INSERT INTO events VALUES (?, ?, ?, ?, ?)',
                        (identifier, sequence, kind, json.dumps(payload, ensure_ascii=False),
                         time.time_ns()))

    def append(self, identifier, kind, payload):
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            self._append(identifier, kind, payload)

    def events(self, identifier):
        with self.lock:
            return [dict(row) | {'payload': json.loads(row['payload'])} for row in
                    self.db.execute('SELECT * FROM events WHERE operation_id=? '
                                    'ORDER BY sequence', (identifier,))]

    def unfinished(self):
        """Unknown operations require filesystem inspection, never automatic replay."""
        with self.lock:
            return [dict(row) for row in self.db.execute('''
                SELECT o.* FROM operations o WHERE NOT EXISTS (
                    SELECT 1 FROM events e WHERE e.operation_id=o.id AND
                    e.kind IN ('succeeded','failed','partial','cancelled','blocked'))
                OR EXISTS (
                    SELECT 1 FROM events started WHERE started.operation_id=o.id
                    AND started.kind='effect_started' AND NOT EXISTS (
                        SELECT 1 FROM events done WHERE done.operation_id=o.id
                        AND done.kind IN ('effect_succeeded','effect_failed','effect_skipped')
                        AND json_extract(done.payload, '$.effect_id') =
                            json_extract(started.payload, '$.effect_id')))
                ORDER BY o.created_at_ns
            ''')]

    def begin_effect(self, operation_id, kind, before_path=None, after_path=None):
        """Must commit before the corresponding filesystem mutation."""
        identifier = uuid.uuid4().hex
        self.append(operation_id, 'effect_started', {
            'effect_id': identifier, 'kind': kind,
            'before_path': before_path, 'after_path': after_path,
        })
        return identifier

    def finish_effect(self, operation_id, effect_id, outcome, evidence):
        if outcome not in ('succeeded', 'failed', 'skipped'):
            raise ValueError('Invalid effect outcome')
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            rows = self.db.execute('SELECT kind, payload FROM events WHERE operation_id=?',
                                   (operation_id,)).fetchall()
            matching = [r['kind'] for r in rows if json.loads(r['payload']).get('effect_id') == effect_id]
            if matching.count('effect_started') != 1 or any(
                    name in ('effect_succeeded', 'effect_failed', 'effect_skipped')
                    for name in matching):
                raise ValueError('Effect missing or already completed')
            self._append(operation_id, 'effect_' + outcome,
                         {'effect_id': effect_id, 'evidence': evidence})

    def close(self):
        with self.lock:
            self.db.close()

    def list_operations(self, *, conversation_id=None, tool=None, limit=20, cursor=None):
        limit = max(1, min(int(limit), 100))
        clauses, args = [], []
        if conversation_id:
            clauses.append('conversation_id=?')
            args.append(conversation_id)
        if tool:
            clauses.append('tool=?')
            args.append(tool)
        if cursor:
            clauses.append('(created_at_ns, id) < (SELECT created_at_ns, id FROM operations WHERE id=?)')
            args.append(cursor)
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        with self.lock:
            rows = [dict(r) for r in self.db.execute(
                'SELECT * FROM operations' + where + ' ORDER BY created_at_ns DESC,id DESC LIMIT ?',
                (*args, limit + 1))]
        return {'items': rows[:limit], 'next_cursor': rows[limit - 1]['id'] if len(rows) > limit else None}

    def backup(self):
        target = self.path.parent / 'backups'
        target.mkdir(exist_ok=True)
        destination = target / ('history-' + str(time.time_ns()) + '.db')
        with self.lock, sqlite3.connect(destination) as backup:
            self.db.backup(backup)
        return destination
