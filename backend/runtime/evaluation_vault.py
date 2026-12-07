"""Disposable per-case archive for evaluation-mode recycle operations."""
import errno
import os
from pathlib import Path
import stat
import uuid

from backend.runtime.effects import fingerprint
from backend.runtime.vault_service import rename_no_replace, safe_ancestors


def archive_evaluation_file(source, sandbox, vault_root):
    sandbox = Path(sandbox).resolve(strict=True)
    source = Path(os.path.abspath(source))
    vault_root = Path(os.path.abspath(vault_root))
    try:
        source.relative_to(sandbox)
    except ValueError as exc:
        raise ValueError('EVALUATION_DELETE_OUTSIDE_SANDBOX') from exc
    try:
        vault_root.resolve(strict=False).relative_to(sandbox)
    except ValueError:
        pass
    else:
        raise ValueError('EVALUATION_VAULT_MUST_BE_OUTSIDE_SANDBOX')

    safe_ancestors(source)
    safe_ancestors(vault_root.parent)
    vault_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    safe_ancestors(vault_root)
    before = fingerprint(source, content=True)
    if not before or not stat.S_ISREG(before['mode']) or before['links'] != 1:
        raise OSError('EVALUATION_VAULT_REQUIRES_ORDINARY_FILE')
    if vault_root.stat().st_dev != before['device']:
        raise OSError(errno.EXDEV, 'EVALUATION_VAULT_CROSS_VOLUME')

    destination = vault_root / uuid.uuid4().hex
    validate = lambda original, archived: (
        original.is_relative_to(sandbox) and archived.is_relative_to(vault_root)
    )
    if os.name == 'nt':
        from backend.runtime.windows_restore import protected_rename
        protected_rename(source, destination, before, validate)
    else:
        rename_no_replace(source, destination)
    after = fingerprint(destination, content=True)
    if not after or any(before.get(key) != after.get(key) for key in ('device', 'inode', 'sha256')):
        raise OSError('EVALUATION_VAULT_CAPTURE_CHANGED')
    return destination
