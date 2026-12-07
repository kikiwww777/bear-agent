"""Rename an opened Windows file while denying concurrent writers and deleters."""
import ctypes
from ctypes import wintypes
import os
import hashlib
from contextlib import contextmanager
from pathlib import Path
from backend.runtime.effects import fingerprint
from backend.runtime.vault_service import safe_ancestors


@contextmanager
def pinned_directories(*paths):
    """Deny delete/rename of directory ancestors for the duration of a mutation."""
    if os.name != 'nt':
        raise OSError('PROTECTED_RESTORE_REQUIRES_WINDOWS')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    handles = []
    try:
        parents = {p for path in paths for p in Path(path).absolute().parents}
        for parent in sorted(parents, key=lambda p: len(p.parts)):
            safe_ancestors(parent)
            handle = create(str(parent), 0x80000000, 3, None, 3, 0x02200000, None)
            if handle == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.append(handle)
            safe_ancestors(parent)
        yield
    finally:
        for handle in reversed(handles):
            close(handle)


def protected_rename(source, destination, expected, validate):
    with pinned_directories(source, destination):
        return _protected_rename(source, destination, expected, validate)


def protected_remove(source, expected, validate):
    with pinned_directories(source):
        return _protected_rename(source, None, expected, validate)


def protected_copy(source, destination, expected):
    """Copy a stable source to a new target while denying concurrent writers."""
    if os.name != 'nt':
        raise OSError('PROTECTED_COPY_REQUIRES_WINDOWS')
    import hashlib
    import msvcrt
    from backend.runtime.vault_service import safe_ancestors
    source, destination = Path(source).absolute(), Path(destination).absolute()
    with pinned_directories(source, destination):
        safe_ancestors(source)
        safe_ancestors(destination)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        read_handle = create(str(source), 0x80000000, 1, None, 3, 0x00200000, None)
        if read_handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        write_handle = None
        try:
            class HandleInfo(ctypes.Structure):
                _fields_ = [('attributes', wintypes.DWORD), ('created', wintypes.FILETIME),
                            ('accessed', wintypes.FILETIME), ('written', wintypes.FILETIME),
                            ('volume', wintypes.DWORD), ('size_hi', wintypes.DWORD),
                            ('size_lo', wintypes.DWORD), ('links', wintypes.DWORD),
                            ('index_hi', wintypes.DWORD), ('index_lo', wintypes.DWORD)]
            query = kernel.GetFileInformationByHandle
            query.argtypes = [wintypes.HANDLE, ctypes.POINTER(HandleInfo)]
            query.restype = wintypes.BOOL
            source_info = HandleInfo()
            if not query(read_handle, ctypes.byref(source_info)):
                raise ctypes.WinError(ctypes.get_last_error())
            source_id = (source_info.index_hi << 32) | source_info.index_lo
            if (source_info.volume, source_id) != (expected['device'], expected['inode']) or source_info.links != 1:
                raise OSError('COPY_SOURCE_CHANGED')
            write_handle = create(str(destination), 0x40000000, 1, None, 1, 0x00200000, None)
            if write_handle == wintypes.HANDLE(-1).value:
                write_handle = None
                raise ctypes.WinError(ctypes.get_last_error())
            src_fd = msvcrt.open_osfhandle(read_handle, os.O_RDONLY | os.O_BINARY)
            read_handle = None
            dst_fd = msvcrt.open_osfhandle(write_handle, os.O_WRONLY | os.O_BINARY)
            write_handle = None
            digest = hashlib.sha256()
            with os.fdopen(src_fd, 'rb') as input_stream, os.fdopen(dst_fd, 'wb') as output:
                for block in iter(lambda: input_stream.read(1024 * 1024), b''):
                    digest.update(block)
                    output.write(block)
                output.flush()
                os.fsync(output.fileno())
                class BasicInfo(ctypes.Structure):
                    _fields_ = [('created', ctypes.c_longlong), ('accessed', ctypes.c_longlong),
                                ('written', ctypes.c_longlong), ('changed', ctypes.c_longlong),
                                ('attributes', wintypes.DWORD), ('padding', wintypes.DWORD)]
                basic = BasicInfo(0,
                                  (source_info.accessed.dwHighDateTime << 32) | source_info.accessed.dwLowDateTime,
                                  (source_info.written.dwHighDateTime << 32) | source_info.written.dwLowDateTime,
                                  0, source_info.attributes, 0)
                set_info = kernel.SetFileInformationByHandle
                set_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
                set_info.restype = wintypes.BOOL
                target_handle = msvcrt.get_osfhandle(output.fileno())
                if not set_info(target_handle, 0, ctypes.byref(basic), ctypes.sizeof(basic)):
                    raise ctypes.WinError(ctypes.get_last_error())
                target_after = fingerprint(destination, content=True)
            if digest.hexdigest() != expected.get('sha256'):
                raise OSError('COPY_SOURCE_CONTENT_CHANGED')
            return target_after
        finally:
            if read_handle is not None:
                close(read_handle)
            if write_handle is not None:
                close(write_handle)


def protected_mkdir(destination):
    """Create a directory only if the destination is still absent."""
    if os.name != 'nt':
        raise OSError('PROTECTED_RESTORE_REQUIRES_WINDOWS')
    from backend.runtime.vault_service import safe_ancestors
    destination = Path(destination).absolute()
    with pinned_directories(destination):
        safe_ancestors(destination)
        destination.mkdir()


def _protected_rename(source, destination, expected, validate):
    if os.name != 'nt':
        raise OSError('PROTECTED_RESTORE_REQUIRES_WINDOWS')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    set_info = kernel.SetFileInformationByHandle
    set_info.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    set_info.restype = wintypes.BOOL
    source = Path(source).absolute()
    destination = Path(destination).absolute() if destination is not None else None
    safe_ancestors(source)
    if destination is not None:
        safe_ancestors(destination)
    # DELETE | GENERIC_READ; only allow other readers until the handle is closed.
    handle = create(str(source), 0x80010000, 1, None, 3, 0x02200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        current = fingerprint(source)
        class HandleInfo(ctypes.Structure):
            _fields_ = [('attributes', wintypes.DWORD), ('created', wintypes.FILETIME),
                        ('accessed', wintypes.FILETIME), ('written', wintypes.FILETIME),
                        ('volume', wintypes.DWORD), ('size_hi', wintypes.DWORD),
                        ('size_lo', wintypes.DWORD), ('links', wintypes.DWORD),
                        ('index_hi', wintypes.DWORD), ('index_lo', wintypes.DWORD)]
        query = kernel.GetFileInformationByHandle
        query.argtypes = [wintypes.HANDLE, ctypes.POINTER(HandleInfo)]
        query.restype = wintypes.BOOL
        info = HandleInfo()
        if not query(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        opened_id = (info.index_hi << 32) | info.index_lo
        if not current or current['inode'] != opened_id or info.links != 1:
            raise OSError('RESTORE_OPENED_OBJECT_CHANGED')
        if current and expected.get('sha256'):
            read = kernel.ReadFile
            read.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                             ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
            read.restype = wintypes.BOOL
            block = ctypes.create_string_buffer(1024 * 1024)
            count = wintypes.DWORD()
            digest = hashlib.sha256()
            while True:
                if not read(handle, block, len(block), ctypes.byref(count), None):
                    raise ctypes.WinError(ctypes.get_last_error())
                if not count.value:
                    break
                digest.update(block.raw[:count.value])
            current['sha256'] = digest.hexdigest()
        if not current or any(current.get(k) != expected.get(k)
                              for k in ('device', 'inode', 'birth_ns', 'sha256') if k in expected):
            raise OSError('RESTORE_SOURCE_CHANGED')
        if not validate(source, destination if destination is not None else source):
            raise PermissionError('RESTORE_BOUNDARY_REJECTED')
        if destination is None:
            delete = wintypes.BOOL(True)
            if not set_info(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
                raise ctypes.WinError(ctypes.get_last_error())
            return
        safe_ancestors(destination)
        class RenameInfo(ctypes.Structure):
            _fields_ = [('replace', wintypes.BOOL), ('root', wintypes.HANDLE),
                        ('length', wintypes.DWORD), ('name', wintypes.WCHAR * 1)]
        name = str(destination).encode('utf-16-le')
        buffer = ctypes.create_string_buffer(RenameInfo.name.offset + len(name) + 2)
        info = RenameInfo.from_buffer(buffer)
        info.replace = False
        info.root = None
        info.length = len(name)
        ctypes.memmove(ctypes.addressof(buffer) + RenameInfo.name.offset, name, len(name))
        if not set_info(handle, 3, buffer, len(buffer)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        close(handle)
