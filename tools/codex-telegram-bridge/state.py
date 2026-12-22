"""Optional local-only session metadata and replay protection."""

import fcntl
import os
from pathlib import Path
import sqlite3
import stat


class StateError(RuntimeError):
    pass


class SessionStore:
    """One database is bound to one workspace, mock chat, operator and thread."""

    def __init__(self, path: Path):
        self.path = path
        self._fd = None
        self._db = None

    def __enter__(self):
        try:
            self._fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            info = os.fstat(self._fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077):
                raise StateError("State file must be private and owned by the operator")
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._db = sqlite3.connect(self.path)
            if os.fstat(self._fd).st_size == 0:
                self._db.executescript("""
                    BEGIN;
                    CREATE TABLE session (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        workspace TEXT NOT NULL,
                        chat_id TEXT NOT NULL,
                        operator_id TEXT NOT NULL,
                        thread_id TEXT,
                        pending INTEGER NOT NULL DEFAULT 0 CHECK (pending IN (0, 1))
                    );
                    CREATE TABLE seen_messages (message_id TEXT PRIMARY KEY NOT NULL);
                    PRAGMA application_id = 1128419911;
                    PRAGMA user_version = 1;
                    COMMIT;
                """)
            elif (self._db.execute("PRAGMA application_id").fetchone() != (1128419911,)
                  or self._db.execute("PRAGMA user_version").fetchone() != (1,)):
                raise StateError("Unsupported state database")
        except (OSError, sqlite3.Error, StateError) as error:
            self.__exit__(None, None, None)
            raise StateError("Could not open private session state") from error
        return self

    def __exit__(self, *_):
        if self._db is not None:
            self._db.close()
            self._db = None
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def select(self, workspace: Path, chat_id: str, operator_id: str) -> str | None:
        binding = (str(workspace), chat_id, operator_id)
        with self._db:
            self._db.execute("""
                INSERT INTO session (id, workspace, chat_id, operator_id) VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO NOTHING
            """, binding)
            existing = self._db.execute("""
                SELECT workspace, chat_id, operator_id, thread_id, pending FROM session WHERE id = 1
            """).fetchone()
            if existing[:3] != binding:
                raise StateError("State belongs to a different workspace or operator")
            if existing[4]:
                raise StateError("Previous turn has no confirmed terminal event")
            return existing[3]

    def bind_thread(self, thread_id: str):
        with self._db:
            result = self._db.execute("""
                UPDATE session SET thread_id = ? WHERE id = 1 AND (thread_id IS NULL OR thread_id = ?)
            """, (thread_id, thread_id))
            if result.rowcount != 1:
                raise StateError("Thread does not match local state")

    def claim(self, message_id: str) -> bool:
        """Record an ID before dispatch, so crashes cannot cause automatic replay."""
        with self._db:
            result = self._db.execute("""
                INSERT INTO seen_messages (message_id) VALUES (?) ON CONFLICT DO NOTHING
            """, (message_id,))
            return result.rowcount == 1

    def begin_turn(self, thread_id: str):
        with self._db:
            result = self._db.execute("""
                UPDATE session SET pending = 1, thread_id = ?
                WHERE id = 1 AND pending = 0 AND (thread_id IS NULL OR thread_id = ?)
            """, (thread_id, thread_id))
            if result.rowcount != 1:
                raise StateError("Unexpected persisted thread or turn state")

    def finish_turn(self):
        with self._db:
            result = self._db.execute(
                "UPDATE session SET pending = 0 WHERE id = 1 AND pending = 1",
            )
            if result.rowcount != 1:
                raise StateError("Unexpected persisted turn state")
