from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock

from .models import canonical, digest, utcnow, uid


class ArtifactStore:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, data: bytes) -> str:
        key = digest(data)
        target = self.root / key[:2] / key
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if digest(target.read_bytes()) != key:
                raise ValueError("ARTIFACT_CORRUPTED")
        else:
            fd, name = tempfile.mkstemp(dir=target.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(name, target)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
        return f"artifact://sha256/{key}"

    def json(self, value) -> str:
        return self.put(canonical(value))

    def read(self, uri: str) -> bytes:
        match = re.fullmatch(r"artifact://sha256/([0-9a-f]{64})", uri)
        if not match:
            raise ValueError("ARTIFACT_URI_DENIED")
        key = match[1]
        path = (self.root / key[:2] / key).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("ARTIFACT_URI_DENIED")
        data = path.read_bytes()
        if digest(data) != key:
            raise ValueError("ARTIFACT_CORRUPTED")
        return data

    def load(self, uri: str):
        return json.loads(self.read(uri))


class State:
    def __init__(self, path: str | Path, *, read_only=False):
        self.path = Path(path).resolve()
        self.read_only = read_only
        if read_only:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            self.db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=30, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        with FileLock(str(self.path) + ".migration.lock", timeout=0):
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            for migration in sorted((Path(__file__).parent / "migrations").glob("*.sql")):
                number = int(migration.name.split("_")[0])
                if number > version:
                    self.db.executescript("BEGIN IMMEDIATE;\n" + migration.read_text(encoding="utf-8") + f"\nPRAGMA user_version={number};\nCOMMIT;")

    def close(self):
        self.db.close()

    def runner_lock(self):
        return FileLock(str(self.path) + ".runner.lock", timeout=0)

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN" if self.read_only else "BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def rows(self, sql, args=()):
        return [dict(r) for r in self.db.execute(sql, args)]

    def one(self, sql, args=()):
        row = self.db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def audit(self, actor, event, source_id=None, run_id=None, details=None):
        self.db.execute("INSERT INTO audit VALUES(?,?,?,?,?,?,?)", (uid("audit"), actor, event, source_id, run_id, utcnow(), json.dumps(details or {}, ensure_ascii=False)))

    def event(self, event_type, aggregate_id, payload, event_id=None):
        event_id = event_id or uid("evt")
        value = {"schema_version": "1.0", **payload, "event_type": event_type, "event_id": event_id}
        self.db.execute("INSERT OR IGNORE INTO outbox_events(event_id,event_type,aggregate_id,payload,created_at) VALUES(?,?,?,?,?)", (event_id, event_type, aggregate_id, canonical(value).decode(), utcnow()))
        return value


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)
