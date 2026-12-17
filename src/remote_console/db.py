from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    credential_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token_hash TEXT NOT NULL UNIQUE,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    credential_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    user_agent TEXT NOT NULL DEFAULT '',
                    remote_addr TEXT NOT NULL DEFAULT '',
                    revoked_at TEXT
                );

                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'chat',
                    status TEXT NOT NULL,
                    close_reason TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_seq INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
                CREATE INDEX IF NOT EXISTS idx_conversations_user
                    ON conversations(user_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            self._conn.commit()
            self._migrate()

    def _columns(self, table: str) -> set[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(row["name"]) for row in rows}

    def _migrate(self) -> None:
        """Upgrade the original TOTP/device-management schema in place.

        Existing TOTP material is erased, all pre-migration browser sessions
        are revoked, and the new credential version is installed. This is
        idempotent and safe for a new database.
        """
        invalidate = False
        had_totp = False
        user_columns = self._columns("users")
        if "credential_version" not in user_columns:
            self._conn.execute(
                "ALTER TABLE users ADD COLUMN credential_version INTEGER NOT NULL DEFAULT 1"
            )
            invalidate = True
        session_columns = self._columns("sessions")
        if "credential_version" not in session_columns:
            self._conn.execute(
                "ALTER TABLE sessions ADD COLUMN credential_version INTEGER NOT NULL DEFAULT 1"
            )
            invalidate = True
        conversation_columns = self._columns("conversations")
        if "mode" not in conversation_columns:
            self._conn.execute(
                "ALTER TABLE conversations ADD COLUMN mode TEXT NOT NULL DEFAULT 'chat'"
            )
        if "totp_secret" in user_columns or "last_totp_counter" in user_columns:
            invalidate = True
            had_totp = True
            if "totp_secret" in user_columns:
                self._conn.execute("UPDATE users SET totp_secret = ''")
            # SQLite 3.35+ removes these obsolete columns. The secret is
            # erased even if an unusually old SQLite cannot drop the column.
            for column in ("last_totp_counter", "totp_secret"):
                if column in user_columns:
                    try:
                        self._conn.execute(f"ALTER TABLE users DROP COLUMN {column}")
                    except sqlite3.OperationalError:
                        pass
        if invalidate:
            self._conn.execute(
                "UPDATE sessions SET revoked_at = ? WHERE revoked_at IS NULL",
                (utc_now(),),
            )
        self._conn.commit()
        if had_totp:
            # Rebuild the database and truncate WAL frames so erased TOTP
            # material is not left in free pages after the schema upgrade.
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._conn.execute("VACUUM")
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            cursor = self._conn.execute(sql, params)
            self._conn.commit()
            return cursor

    # Users
    def has_owner(self) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
            return row is not None

    def get_owner(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users ORDER BY id LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def set_owner(self, username: str, password_hash: str) -> None:
        """Create the single owner or replace local credentials.

        Replacing credentials increments the version and revokes every old
        browser session, including sessions belonging to the current user.
        """
        with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM users ORDER BY id LIMIT 1"
            ).fetchone()
            if existing:
                self._conn.execute(
                    """
                    UPDATE users
                    SET username = ?, password_hash = ?,
                        credential_version = credential_version + 1
                    WHERE id = ?
                    """,
                    (username, password_hash, existing["id"]),
                )
                self._conn.execute(
                    """
                    UPDATE sessions SET revoked_at = ?
                    WHERE user_id = ? AND revoked_at IS NULL
                    """,
                    (utc_now(), existing["id"]),
                )
                self._conn.execute("DELETE FROM users WHERE username = ? AND id != ?", (username, existing["id"]))
            else:
                self._conn.execute(
                    """
                    INSERT INTO users(username, password_hash, credential_version, created_at)
                    VALUES (?, ?, 1, ?)
                    """,
                    (username, password_hash, utc_now()),
                )
            self._conn.commit()

    def update_credentials(
        self,
        user_id: int,
        username: str,
        password_hash: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE users
                SET username = ?, password_hash = ?,
                    credential_version = credential_version + 1
                WHERE id = ?
                """,
                (username, password_hash, user_id),
            )
            self._conn.execute(
                """
                UPDATE sessions SET revoked_at = ?
                WHERE user_id = ? AND revoked_at IS NULL
                """,
                (utc_now(), user_id),
            )
            self._conn.commit()

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE username = ?", (username,)
            ).fetchone()
            return dict(row) if row else None

    def get_user_by_id(self, user_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            return dict(row) if row else None

    # Browser sessions
    def create_session(
        self,
        token_hash: str,
        user_id: int,
        credential_version: int,
        user_agent: str,
        remote_addr: str,
    ) -> int:
        now = utc_now()
        # The server session has no idle or absolute expiry. The browser
        # cookie is rolling and renewed on authenticated requests. This
        # sentinel only satisfies the legacy NOT NULL column for upgraded DBs.
        expires_at = "9999-12-31T23:59:59+00:00"
        cursor = self._execute(
            """
            INSERT INTO sessions(
                token_hash, user_id, credential_version, created_at,
                last_seen_at, expires_at,
                user_agent, remote_addr
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                token_hash,
                user_id,
                credential_version,
                now,
                now,
                expires_at,
                user_agent,
                remote_addr,
            ),
        )
        return int(cursor.lastrowid)

    def get_session(self, token_hash: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT s.*, u.username, u.credential_version AS current_version
                FROM sessions s JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ? AND s.revoked_at IS NULL
                  AND s.credential_version = u.credential_version
                """,
                (token_hash,),
            ).fetchone()
            if not row:
                return None
            self._conn.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE id = ?",
                (utc_now(), row["id"]),
            )
            self._conn.commit()
            return dict(row)

    def revoke_session(self, token_hash: str) -> None:
        self._execute(
            "UPDATE sessions SET revoked_at = ? WHERE token_hash = ?",
            (utc_now(), token_hash),
        )

    def revoke_all_sessions(self, user_id: int) -> None:
        self._execute(
            """
            UPDATE sessions SET revoked_at = ?
            WHERE user_id = ? AND revoked_at IS NULL
            """,
            (utc_now(), user_id),
        )

    # Local application settings (voice provider credentials never leave host)
    def get_setting(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else None

    def set_setting(self, key: str, value: str) -> None:
        self._execute(
            """
            INSERT INTO app_settings(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )

    # Conversations
    def create_conversation(
        self,
        conversation_id: str,
        user_id: int,
        title: str,
        cwd: str,
        mode: str = "chat",
    ) -> dict[str, Any]:
        now = utc_now()
        self._execute(
            """
            INSERT INTO conversations(
                id, user_id, title, cwd, mode, status, close_reason,
                created_at, updated_at, last_seq
            ) VALUES (?, ?, ?, ?, ?, 'running', NULL, ?, ?, 0)
            """,
            (conversation_id, user_id, title, cwd, mode, now, now),
        )
        return self.get_conversation(conversation_id, user_id)  # type: ignore[return-value]

    def get_conversation(
        self, conversation_id: str, user_id: int | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            if user_id is None:
                row = self._conn.execute(
                    "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT * FROM conversations
                    WHERE id = ? AND user_id = ?
                    """,
                    (conversation_id, user_id),
                ).fetchone()
            return dict(row) if row else None

    def list_conversations(self, user_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM conversations
                WHERE user_id = ?
                ORDER BY updated_at DESC
                """,
                (user_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def running_conversations(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM conversations WHERE status = 'running'"
            ).fetchall()
            return [dict(row) for row in rows]

    def update_conversation_seq(
        self, conversation_id: str, seq: int, title: str | None = None
    ) -> None:
        now = utc_now()
        if title is None:
            self._execute(
                """
                UPDATE conversations
                SET last_seq = ?, updated_at = ?
                WHERE id = ?
                """,
                (seq, now, conversation_id),
            )
        else:
            self._execute(
                """
                UPDATE conversations
                SET last_seq = ?, title = ?, updated_at = ?
                WHERE id = ?
                """,
                (seq, title, now, conversation_id),
            )

    def mark_closed(
        self,
        conversation_id: str,
        reason: str,
        seq: int | None = None,
    ) -> None:
        now = utc_now()
        if seq is None:
            self._execute(
                """
                UPDATE conversations
                SET status = 'closed', close_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (reason, now, conversation_id),
            )
        else:
            self._execute(
                """
                UPDATE conversations
                SET status = 'closed', close_reason = ?, updated_at = ?, last_seq = ?
                WHERE id = ?
                """,
                (reason, now, seq, conversation_id),
            )

    def mark_running(self, conversation_id: str, user_id: int) -> None:
        self._execute(
            """
            UPDATE conversations
            SET status = 'running', close_reason = NULL, updated_at = ?
            WHERE id = ? AND user_id = ?
            """,
            (utc_now(), conversation_id, user_id),
        )

    def delete_conversation(self, conversation_id: str, user_id: int) -> bool:
        cursor = self._execute(
            """
            DELETE FROM conversations
            WHERE id = ? AND user_id = ? AND status = 'closed'
            """,
            (conversation_id, user_id),
        )
        return cursor.rowcount == 1

