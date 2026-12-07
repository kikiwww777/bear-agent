"""Deterministic local compensation plans; no model text is used as evidence."""
import os
import stat
from pathlib import Path
from backend.runtime.effects import fingerprint
from backend.runtime.vault_service import safe_ancestors
from backend.runtime.locking import runtime_lock


def _ordinary_file(info):
    return bool(info and stat.S_ISREG(info['mode']) and info['links'] == 1)


def _same_object(expected, current):
    return bool(expected and current and expected.get('inode') and
                (expected['device'], expected['inode'], expected.get('birth_ns')) ==
                (current['device'], current['inode'], current.get('birth_ns')))


def _effects(store, operation):
    events = store.events(operation)
    if not events:
        raise ValueError('UNKNOWN_OPERATION')
    done = {e['payload']['effect_id']: e for e in events
            if e['kind'] in {'effect_succeeded', 'effect_failed', 'effect_skipped'}}
    undone = {e['payload']['effect_id'] for e in events if e['kind'] == 'effect_undone'}
    items = []
    for event in events:
        if event['kind'] != 'effect_started':
            continue
        item = dict(event['payload'], operation_id=operation)
        ending = done.get(item['effect_id'])
        item['evidence'] = ending['payload'].get('evidence', {}) if ending else {}
        item['status'] = ('skipped' if item['effect_id'] in undone or
                          (ending and ending['kind'] != 'effect_succeeded') else
                          'pending' if ending else 'conflict')
        item['reason'] = 'ALREADY_UNDONE' if item['effect_id'] in undone else 'EXECUTION_STATE_UNKNOWN'
        items.append(item)
    return items


def _plan(store, operation_ids):
    from backend.runtime.permission_service import snapshot
    state, items = {}, []
    permission_state = None
    def key(path):
        return os.path.normcase(os.path.abspath(path))
    def get(path):
        name = key(path)
        if name not in state:
            safe_ancestors(path)
            state[name] = fingerprint(path, content=True)
        return state[name]
    for operation in operation_ids:
        for item in reversed(_effects(store, operation)):
            if item['status'] != 'pending':
                items.append(item)
                continue
            kind, evidence = item['kind'], item['evidence']
            item.update(status='unrecoverable', reason='UNSUPPORTED_EFFECT')
            try:
                if kind == 'permission':
                    actual = permission_state if permission_state is not None else snapshot()
                    expected = evidence['config_after']
                    matches = actual == expected if permission_state is None else actual['data'] == expected['data']
                    if matches:
                        item.update(status='clean', reason='PERMISSION_UNCHANGED')
                        permission_state = evidence['config_before']
                    else:
                        item.update(status='conflict', reason='PERMISSION_CONFIG_CHANGED')
                elif kind in {'copy', 'move', 'rename', 'vault_delete', 'mkdir'}:
                    source = item['after_path']
                    current, expected = get(source), evidence.get('after')
                    if kind == 'vault_delete' and Path(source).parent != store.path.parent / 'vault':
                        raise ValueError('INVALID_VAULT_LOCATION')
                    if not _same_object(expected, current):
                        item.update(status='conflict', reason='FILE_MISSING_OR_REPLACED')
                    elif kind == 'mkdir':
                        children = [p for p in Path(source).iterdir() if get(p) is not None]
                        if children:
                            item.update(status='conflict', reason='DIRECTORY_NOT_EMPTY')
                        else:
                            item.update(status='clean', reason='EMPTY_CREATED_DIRECTORY')
                            state[key(source)] = None
                    elif kind == 'rename' and stat.S_ISDIR(current['mode']):
                        if get(item['before_path']) is not None:
                            item.update(status='conflict', reason='ORIGINAL_PATH_OCCUPIED')
                        else:
                            item.update(status='clean', reason='PRESERVE_DIRECTORY_CONTENT')
                            state[key(item['before_path'])] = current
                            state[key(source)] = None
                    elif not _ordinary_file(current):
                        item.update(status='conflict', reason='UNSUPPORTED_FILE_IDENTITY')
                    elif kind in {'copy', 'vault_delete'} and (not expected.get('sha256') or expected['sha256'] != current.get('sha256')):
                        item.update(status='conflict', reason='COPY_CONTENT_CHANGED' if kind == 'copy' else 'VAULT_CONTENT_CHANGED')
                    elif kind == 'copy':
                        item.update(status='clean', reason='COPY_UNCHANGED')
                        state[key(source)] = None
                    elif get(item['before_path']) is not None:
                        item.update(status='conflict', reason='ORIGINAL_PATH_OCCUPIED')
                    elif kind != 'vault_delete' and evidence.get('before', {}).get('device') != current['device']:
                        item.update(status='conflict', reason='CROSS_VOLUME_REQUIRES_VERIFICATION')
                    else:
                        changed = (expected['size'], expected['mtime_ns']) != (current['size'], current['mtime_ns'])
                        item.update(status='compatible' if changed else 'clean', reason='VAULT_VERIFIED' if kind == 'vault_delete' else 'PRESERVE_CURRENT_CONTENT')
                        state[key(item['before_path'])] = current
                        state[key(source)] = None
            except (OSError, ValueError):
                item.update(status='conflict', reason='CANNOT_VERIFY_FILE')
            items.append(item)
    pending = [i for i in items if i['status'] != 'skipped']
    ready = bool(pending) and all(i['status'] in {'clean', 'compatible'} for i in pending)
    return {'operation_ids': list(operation_ids), 'items': items,
            'executable': ready and os.name == 'nt',
            'reason': 'LOCAL_CONFIRMATION_REQUIRED' if ready else 'CONFLICT_OR_NOTHING_TO_UNDO'}


def get_restore_preview(store, operation_id):
    return dict(_plan(store, [operation_id]), operation_id=operation_id)


def conversation_preview(store, conversation_id):
    with store.lock:
        row = store.db.execute('SELECT ended_at_ns FROM conversations WHERE id=?', (conversation_id,)).fetchone()
        if not row or row['ended_at_ns'] is None:
            raise ValueError('CONVERSATION_MUST_BE_CLOSED')
        operations = [r[0] for r in store.db.execute(
            "SELECT id FROM operations WHERE conversation_id=? AND tool!='undo' ORDER BY created_at_ns DESC,id DESC",
            (conversation_id,)) if _effects(store, r[0])]
    return dict(_plan(store, operations), conversation_id=conversation_id)


def turn_preview(store, turn_id):
    with store.lock:
        row = store.db.execute('SELECT conversation_id FROM turns WHERE id=?',
                               (turn_id,)).fetchone()
        if not row:
            raise ValueError('UNKNOWN_TURN')
        operations = [r[0] for r in store.db.execute(
            "SELECT id FROM operations WHERE turn_id=? AND tool!='undo' "
            "ORDER BY created_at_ns DESC,id DESC", (turn_id,)) if _effects(store, r[0])]
    if not operations:
        raise ValueError('TURN_HAS_NO_RECORDED_EFFECTS')
    return dict(_plan(store, operations), turn_id=turn_id,
                conversation_id=row['conversation_id'])


def _execute(store, preview, confirm, validate):
    from backend.runtime.windows_restore import protected_rename, protected_remove
    from backend.runtime.permission_service import restore_permission, snapshot
    if not preview['executable']:
        raise ValueError('UNDO_PLAN_NOT_EXECUTABLE')
    if not confirm(preview):
        return {'status': 'cancelled', 'restored': 0}
    with runtime_lock(store):
        current = _plan(store, preview['operation_ids'])
        if current['items'] != preview['items'] or not current['executable']:
            raise ValueError('UNDO_PREVIEW_CHANGED')
        claim = 'undo:' + ':'.join(item['effect_id'] for item in current['items'] if item['status'] != 'skipped')
        operation = preview['operation_ids'][0]
        row = store.db.execute('SELECT conversation_id FROM operations WHERE id=?', (operation,)).fetchone()
        undo, created = store.begin_operation(row['conversation_id'], 'undo', claim)
        if not created:
            raise ValueError('UNDO_ALREADY_STARTED_REQUIRES_INSPECTION')
        store.append(undo, 'undo_of', {'operation_ids': preview['operation_ids']})
        completed, permission_restored = 0, False
        try:
            for item in current['items']:
                if item['status'] == 'skipped':
                    continue
                kind = item['kind']
                if kind == 'permission':
                    source = target = item['before_path']
                else:
                    source = item['after_path']
                    target = item['before_path']
                    if kind in {'copy', 'mkdir'}:
                        target = None
                allowed = (getattr(validate, 'permission', lambda p: validate(p, p))(Path(source))
                           if kind == 'permission' else
                           validate(Path(source), Path(target) if target is not None else Path(source)))
                if not allowed:
                    raise PermissionError('RESTORE_BOUNDARY_REJECTED')
                effect = store.begin_effect(undo, 'restore', source, target)
                if kind == 'permission':
                    evidence = dict(item['evidence'])
                    if permission_restored and snapshot()['data'] == evidence['config_after']['data']:
                        evidence['config_after'] = snapshot()
                    restore_permission(evidence)
                    permission_restored = True
                else:
                    if kind == 'copy':
                        protected_remove(source, item['evidence']['after'], validate)
                    elif kind == 'mkdir':
                        protected_remove(source, item['evidence']['after'], validate)
                    else:
                        protected_rename(source, target, item['evidence']['after'], validate)
                store.finish_effect(undo, effect, 'succeeded', {'undo_of_effect': item['effect_id']})
                store.append(item['operation_id'], 'effect_undone', {'effect_id': item['effect_id'], 'undo_id': undo})
                completed += 1
            store.append(undo, 'succeeded', {'restored': completed})
        except Exception as exc:
            store.append(undo, 'interrupted', {'restored': completed, 'error_type': type(exc).__name__})
            raise
        return {'status': 'succeeded', 'restored': completed, 'undo_id': undo}


def execute_undo(store, operation_id, *, confirm, validate):
    return _execute(store, get_restore_preview(store, operation_id), confirm, validate)


def restore_conversation(store, conversation_id, *, confirm, validate):
    return _execute(store, conversation_preview(store, conversation_id), confirm, validate)


def restore_turn(store, turn_id, *, confirm, validate):
    return _execute(store, turn_preview(store, turn_id), confirm, validate)
