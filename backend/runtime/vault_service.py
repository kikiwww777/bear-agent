"""Same-volume, non-overwriting archive for locally journaled deletes."""
import ctypes
import errno
import os
from pathlib import Path
import stat
import uuid
from backend.runtime.effects import active_operation, fingerprint


def rename_no_replace(source, target):
    if os.name == 'nt':
        os.rename(source, target)  # Windows rename fails if the target exists.
    elif os.name == 'posix':
        libc = ctypes.CDLL(None, use_errno=True)
        primitive = getattr(libc, 'renameat2', None)
        if primitive is None:
            raise OSError('ATOMIC_NO_REPLACE_UNAVAILABLE')
        primitive.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                              ctypes.c_char_p, ctypes.c_uint]
        primitive.restype = ctypes.c_int
        if primitive(-100, os.fsencode(source), -100, os.fsencode(target), 1):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))
    else:
        raise OSError('ATOMIC_NO_REPLACE_UNAVAILABLE')


def safe_ancestors(path):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if os.path.lexists(part):
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 1024:
                raise OSError('REPARSE_POINT_NOT_SUPPORTED')


def archive_deleted_file(source, *, expected=None):
    context = active_operation.get()
    if context is None:
        raise OSError('VAULT_HISTORY_REQUIRED')
    store, operation = context
    if os.name != 'nt':
        raise OSError('HISTORY_MUTATIONS_REQUIRE_WINDOWS_HANDLE_PROTECTION')
    source = Path(source).absolute()
    vault = store.path.parent / 'vault'
    safe_ancestors(source)
    safe_ancestors(vault)
    before = expected or fingerprint(source, content=True)
    if not before or not stat.S_ISREG(before['mode']) or before['links'] != 1:
        raise OSError('VAULT_REQUIRES_ORDINARY_FILE')
    vault.mkdir(mode=0o700, exist_ok=True)
    # Cross-volume copy/delete needs handle-based source protection; fail before mutation.
    if vault.stat().st_dev != before['device']:
        raise OSError(errno.EXDEV, 'VAULT_CROSS_VOLUME_NOT_IMPLEMENTED')
    try:
        source.relative_to(vault)
    except ValueError:
        pass
    else:
        raise OSError('VAULT_SELF_OPERATION_FORBIDDEN')
    entry = uuid.uuid4().hex
    destination = vault / entry
    effect = store.begin_effect(operation, 'vault_delete', str(source), str(destination))
    store.append(operation, 'vault_prepared', {
        'effect_id': effect, 'vault_entry_id': entry, 'before': before,
    })
    try:
        if os.name == 'nt':
            from backend.runtime.windows_restore import protected_rename
            protected_rename(source, destination, before, lambda s, d: True)
        else:
            rename_no_replace(source, destination)
        after = fingerprint(destination, content=True)
        if not after or any(before[k] != after[k] for k in ('device', 'inode', 'sha256')):
            raise OSError('VAULT_CAPTURE_CHANGED_REQUIRES_INSPECTION')
        store.finish_effect(operation, effect, 'succeeded', {
            'before': before, 'after': after, 'vault_entry_id': entry,
            'undoable': os.name == 'nt', 'reason': 'REQUIRES_FRESH_PREVIEW_AND_LOCAL_CONFIRMATION',
        })
        return destination
    except Exception as exc:
        store.append(operation, 'effect_interrupted', {
            'effect_id': effect, 'error_type': type(exc).__name__,
        })
        raise
