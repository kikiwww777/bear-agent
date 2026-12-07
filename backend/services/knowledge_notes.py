"""Local versioned user notes. Physical subject locations stay in this database."""
import hashlib
import json
import os
import re
import sqlite3
import unicodedata
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from backend.privacy.egress import ModelEgressGuard
from backend.privacy.virtual_paths import PrivacyBoundaryError
from backend.runtime.protection import is_protected, protect
from backend.utils.path_permissions import get_permission

SCHEMA = """
CREATE TABLE IF NOT EXISTS subjects(
 id TEXT PRIMARY KEY,path TEXT NOT NULL,identity TEXT NOT NULL,kind TEXT NOT NULL,
 UNIQUE(path,identity));
CREATE TABLE IF NOT EXISTS entries(
 entry_id TEXT PRIMARY KEY,subject TEXT REFERENCES subjects(id),text TEXT NOT NULL,
 revision INTEGER NOT NULL,removed INTEGER NOT NULL DEFAULT 0,updated TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS active_text ON entries(subject,text) WHERE removed=0;
CREATE TABLE IF NOT EXISTS revisions(
 entry_id TEXT,revision INTEGER,action TEXT,text TEXT,session TEXT,turn TEXT,message TEXT,
 changed TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(entry_id,revision));
CREATE TABLE IF NOT EXISTS requests(
 session TEXT,turn TEXT,call TEXT,digest TEXT,response TEXT,PRIMARY KEY(session,turn,call));
"""
SELECT = """SELECT e.*,s.path,s.identity,s.kind FROM entries e
 JOIN subjects s ON e.subject=s.id"""
SECRET = re.compile(r'(?i)(?:sk-[\w-]{8,}|bearer\s+\S+|(?:password|token|api[_-]?key|secret|密码|密钥)\s*[:=：]|-----BEGIN .*PRIVATE KEY)')


def identity(path):
    st = os.stat(path)
    if not st.st_ino:
        raise ValueError("unavailable")
    return f"{st.st_dev}:{st.st_ino}:{getattr(st,'st_birthtime_ns',st.st_ctime_ns if os.name=='nt' else '')}"


def score(query, text):
    query, text = query.casefold().strip(), text.casefold()
    if query and query in text:
        return 10 + len(query)
    words = set(re.findall(r'[a-z0-9]+', query))
    pairs = {a+b for a,b in zip(query,query[1:]) if '\u3400' <= a <= '\u9fff' and '\u3400' <= b <= '\u9fff'}
    return sum(word in text for word in words | pairs)


class KnowledgeNotes:
    def __init__(self, path, registry):
        self.path = Path(path)
        self.registry = registry
        protect(self.path.parent)

    @contextmanager
    def connection(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError("unsupported_database")
            if not version:
                db.executescript("BEGIN IMMEDIATE;" + SCHEMA + "PRAGMA user_version=1;COMMIT;")
            yield db

    def visible(self, session, row):
        path = row["path"]
        if get_permission(path) == "BLOCKED" or not self.registry.authorizes(session,path):
            return None
        result = dict(kind="user_note", entry_id=row["entry_id"], revision=row["revision"],
                      content=row["text"], updated_at=row["updated"], location="needs_verification")
        try:
            if identity(path) == row["identity"]:
                result.update(location="verified",subject_ref=self.registry.register_path(session,path,row["kind"]))
        except (OSError, ValueError):
            pass
        return result

    def search(self, session, query, limit):
        if not self.path.exists():
            return []
        hits = []
        with self.connection() as db:
            for row in db.execute(SELECT+" WHERE removed=0 ORDER BY entry_id"):
                rank = score(query,row["text"])
                if rank and (note := self.visible(session,row)):
                    hits.append(dict(note,score=rank))
        return sorted(hits,key=lambda hit:-hit["score"])[:limit]

    def read(self, session, entry_id):
        with self.connection() as db:
            row = db.execute(SELECT+" WHERE entry_id=? AND removed=0",(entry_id,)).fetchone()
            note = self.visible(session,row) if row else None
            return dict(status="ok",**note) if note else dict(status="unavailable")

    def write(self, origin, action, subject_ref=None, text=None, entry_id=None, expected_revision=None):
        session,turn,message,call = origin
        if not all(origin):
            raise ValueError("missing_user_source")
        if text is not None:
            text = unicodedata.normalize("NFC",text.strip())
            if not 1 <= len(text) <= 500 or SECRET.search(text) or re.search(r'[/\\]|[A-Za-z]:',text):
                raise ValueError("invalid_note")
            ModelEgressGuard(self.registry).check(session,{"messages":[text]})
        digest = hashlib.sha256(json.dumps([action,subject_ref,text,entry_id,expected_revision]).encode()).hexdigest()
        key = (session,turn,call)
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT digest,response FROM requests WHERE session=? AND turn=? AND call=?",key).fetchone()
            if previous:
                if previous["digest"] != digest:
                    raise ValueError("request_mismatch")
                result = json.loads(previous["response"])
                row = db.execute(SELECT+" WHERE entry_id=?",(result["entry_id"],)).fetchone()
                return result if row and self.visible(session,row) else dict(status="unavailable")
            if action == "add":
                path = self.registry.resolve_path(session,subject_ref,"read")
                if get_permission(path) == "BLOCKED" or is_protected(path):
                    raise ValueError("unavailable")
                path = os.path.realpath(path)
                ident = identity(path)
                kind = "directory" if os.path.isdir(path) else "file"
                db.execute("INSERT OR IGNORE INTO subjects VALUES(?,?,?,?)",(uuid.uuid4().hex,path,ident,kind))
                subject = db.execute("SELECT id FROM subjects WHERE path=? AND identity=?",(path,ident)).fetchone()[0]
                row = db.execute("SELECT * FROM entries WHERE subject=? AND text=? AND removed=0",(subject,text)).fetchone()
                if row:
                    status,entry_id,revision = "unchanged",row["entry_id"],row["revision"]
                else:
                    status,entry_id,revision = "created","note_"+uuid.uuid4().hex,1
                    db.execute("INSERT INTO entries VALUES(?,?,?,1,0,CURRENT_TIMESTAMP)",(entry_id,subject,text))
            else:
                row = db.execute(SELECT+" WHERE entry_id=? AND removed=0",(entry_id,)).fetchone()
                if not row or not self.visible(session,row):
                    return dict(status="unavailable")
                revision = row["revision"]
                if revision != expected_revision:
                    return dict(status="conflict",revision=revision,entry_id=entry_id)
                status = "removed" if action=="remove" else "updated" if text!=row["text"] else "unchanged"
                if status != "unchanged":
                    revision += 1
                    db.execute("UPDATE entries SET text=?,revision=?,removed=?,updated=CURRENT_TIMESTAMP WHERE entry_id=?",
                               (text or row["text"],revision,action=="remove",entry_id))
            if status != "unchanged":
                db.execute("INSERT INTO revisions(entry_id,revision,action,text,session,turn,message) VALUES(?,?,?,?,?,?,?)",
                           (entry_id,revision,action,text,session,turn,message))
            result = dict(status=status,entry_id=entry_id,revision=revision)
            db.execute("INSERT INTO requests VALUES(?,?,?,?,?)",(*key,digest,json.dumps(result)))
            return result
