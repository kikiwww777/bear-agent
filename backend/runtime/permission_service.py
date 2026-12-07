"""Conservative permission compensation: refuse any intervening config change."""
import hashlib
import json
import os
import tempfile
from backend.runtime.effects import active_operation


def snapshot():
    from backend.utils import path_permissions as permissions
    path = permissions._CONFIG_FILE
    if not path.exists():
        return {'exists': False, 'data': None, 'signature': None}
    data = path.read_bytes()
    info = path.stat()
    return {'exists': True, 'data': data.decode('utf-8'),
            'signature': [info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
                          hashlib.sha256(data).hexdigest()]}


def atomic_write(data):
    from backend.utils import path_permissions as permissions
    path = permissions._CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.bear-permission-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def change_permission(path, permission, action):
    context = active_operation.get()
    if context is None:
        return action()
    store, operation = context
    before = snapshot()
    effect = store.begin_effect(operation, 'permission', path, path)
    store.append(operation, 'permission_prepared', {'effect_id': effect, 'before': before})
    try:
        result = action()
        store.finish_effect(operation, effect, 'succeeded', {
            'config_before': before, 'config_after': snapshot(), 'permission': permission,
        })
        return result
    except Exception as exc:
        store.append(operation, 'effect_interrupted', {'effect_id': effect, 'error_type': type(exc).__name__})
        raise


def restore_permission(evidence):
    from backend.utils import path_permissions as permissions
    if snapshot() != evidence['config_after']:
        raise ValueError('PERMISSION_CONFIG_CHANGED')
    before = evidence['config_before']
    # Restore absence of an explicit rule by writing the previous object (possibly {}).
    atomic_write(before['data'] if before['exists'] else '{}')
    permissions.load_permissions()
