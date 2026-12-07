"""Local per-file evidence. No paths or fingerprints are returned to the model."""
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
import stat


active_operation = ContextVar('bear_active_operation', default=None)
active_turn_id = ContextVar('bear_active_turn_id', default=None)


def ensure_directory(target):
    target = Path(target)
    if active_operation.get() is None:
        target.mkdir(parents=True, exist_ok=True)
        return
    from backend.runtime.vault_service import safe_ancestors
    safe_ancestors(target)
    missing = []
    cursor = target
    while not cursor.exists():
        missing.append(cursor)
        cursor = cursor.parent
    for directory in reversed(missing):
        file_change('mkdir', None, directory, directory.mkdir)


def fingerprint(path, *, content=False):
    if path is None:
        return None
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    result = {'device': info.st_dev, 'inode': info.st_ino,
              'size': info.st_size, 'mtime_ns': info.st_mtime_ns,
              'mode': info.st_mode, 'links': info.st_nlink}
    if os.name == 'nt':
        result['birth_ns'] = getattr(info, 'st_birthtime_ns', info.st_ctime_ns)
    if content and stat.S_ISREG(info.st_mode):
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise OSError('FILE_CHANGED_DURING_CAPTURE')
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
            after = os.fstat(stream.fileno())
        current = path.lstat()
        fields = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        if fields(info) != fields(after) or fields(info) != fields(current):
            raise OSError('FILE_CHANGED_DURING_CAPTURE')
        result['sha256'] = digest.hexdigest()
    return result


def reject_unprotected_overwrite(target, expected=None):
    if active_operation.get() is not None and os.path.lexists(target):
        from backend.runtime.vault_service import archive_deleted_file
        if expected is None:
            raise OSError('OVERWRITE_TARGET_CHANGED')
        archive_deleted_file(target, expected=expected)


def file_change(kind, source, target, action):
    """Capture evidence around a single primitive; exceptions retain an unknown Effect."""
    context = active_operation.get()
    if context is None:
        return action()
    if os.name != 'nt':
        raise OSError('HISTORY_MUTATIONS_REQUIRE_WINDOWS_HANDLE_PROTECTION')
    store, operation = context
    from backend.runtime.vault_service import safe_ancestors
    if source is not None:
        safe_ancestors(source)
    if target is not None:
        safe_ancestors(target)
    source_text = str(source) if source is not None else None
    target_text = str(target) if target is not None else None
    before = fingerprint(source, content=kind in {'copy', 'delete', 'recycle'})
    previous_target = fingerprint(target)
    effect = store.begin_effect(operation, kind, source_text, target_text)
    store.append(operation, 'effect_evidence', {
        'effect_id': effect, 'before': before, 'previous_target': previous_target,
    })
    try:
        if kind in {'move', 'rename'} and os.name == 'nt' and before:
            from backend.runtime.windows_restore import protected_rename
            result = protected_rename(source, target, before, lambda s, d: True)
        elif kind == 'delete' and os.name == 'nt' and before:
            from backend.runtime.windows_restore import protected_remove
            protected_remove(source, before, lambda s, d: True)
        elif kind == 'copy' and os.name == 'nt':
            from backend.runtime.windows_restore import protected_copy
            result = protected_copy(source, target, before)
        elif kind == 'mkdir' and os.name == 'nt':
            from backend.runtime.windows_restore import protected_mkdir
            result = protected_mkdir(target)
        else:
            result = action()
        after = fingerprint(target, content=kind == 'copy')
        if kind == 'copy' and result is not None and (not after or any(
                after.get(key) != result.get(key) for key in ('device', 'inode', 'birth_ns', 'sha256'))):
            raise OSError('COPY_TARGET_CHANGED_AFTER_CREATION')
        store.finish_effect(operation, effect, 'succeeded', {
            'before': before, 'after': after,
            'undoable': os.name == 'nt' and kind in {'copy', 'move', 'rename', 'mkdir'},
            'reason': 'REQUIRES_FRESH_PREVIEW_AND_LOCAL_CONFIRMATION',
        })
        return result
    except Exception as exc:
        store.append(operation, 'effect_interrupted', {
            'effect_id': effect, 'error_type': type(exc).__name__,
        })
        raise
