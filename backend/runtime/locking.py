"""Serialize runtime mutations across threads and local processes."""
from contextlib import contextmanager
import hashlib
import os
from threading import RLock

_lock = RLock()


class ConversationLease:
    """Hold an OS lock so one process at a time can write a conversation thread."""
    def __init__(self, store, conversation_id):
        lock_dir = store.path.parent / 'active-conversations'
        lock_dir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(conversation_id.encode('utf-8')).hexdigest()
        self.stream = open(lock_dir / (key + '.lock'), 'a+b')
        self.stream.seek(0, os.SEEK_END)
        if self.stream.tell() == 0:
            self.stream.write(b'0')
            self.stream.flush()
        self.stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.stream.close()
            raise RuntimeError('CONVERSATION_ALREADY_OPEN') from exc

    def close(self):
        if not self.stream or self.stream.closed:
            return
        try:
            self.stream.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream, fcntl.LOCK_UN)
        finally:
            self.stream.close()


@contextmanager
def runtime_lock(store):
    with _lock:
        with open(store.path.parent / 'runtime.lock', 'a+b') as stream:
            stream.seek(0)
            stream.write(b'0')
            stream.flush()
            stream.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                stream.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_UN)
