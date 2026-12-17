from __future__ import annotations

import sqlite3
from pathlib import Path

from remote_console.db import Database


def old_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            totp_secret TEXT NOT NULL,
            last_totp_counter INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token_hash TEXT NOT NULL UNIQUE,
            user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            user_agent TEXT NOT NULL DEFAULT '',
            remote_addr TEXT NOT NULL DEFAULT '',
            revoked_at TEXT
        );
        CREATE TABLE conversations (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            cwd TEXT NOT NULL,
            status TEXT NOT NULL,
            close_reason TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_seq INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO users(
            id, username, password_hash, totp_secret, last_totp_counter, created_at
        ) VALUES (1, 'owner', 'hash', 'OLD-SECRET', 10, 'now');
        INSERT INTO sessions(
            token_hash, user_id, created_at, last_seen_at, expires_at
        ) VALUES ('old-token', 1, 'now', 'now', '2099-01-01');
        """
    )
    connection.commit()
    connection.close()


def test_migration_erases_totp_and_revokes_old_sessions(tmp_path: Path) -> None:
    path = tmp_path / "console.sqlite3"
    old_database(path)
    db = Database(path)
    try:
        user = db.get_owner()
        assert user is not None
        assert "totp_secret" not in user
        assert "last_totp_counter" not in user
        assert int(user["credential_version"]) == 1
        assert db.get_session("old-token") is None
        raw = path.read_bytes()
        assert b"OLD-SECRET" not in raw
    finally:
        db.close()
