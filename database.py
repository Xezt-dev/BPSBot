
import sqlite3
from datetime import datetime, timezone

DATABASE = "moderation.db"


def get_connection():
    connection = sqlite3.connect(DATABASE)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_database():
    with get_connection() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS bans (
                user_id TEXT PRIMARY KEY,
                thread_id TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                first_detected TEXT,
                last_synced TEXT
            )
        """)

    print("[DATABASE] SQLite database initialized.")


def get_ban(user_id):
    with get_connection() as db:
        return db.execute(
            "SELECT * FROM bans WHERE user_id = ?",
            (str(user_id),)
        ).fetchone()


def save_ban(user_id, thread_id=None, active=True):
    now = datetime.now(timezone.utc).isoformat()

    with get_connection() as db:
        existing = get_ban(user_id)

        if existing:
            db.execute("""
                UPDATE bans
                SET thread_id = COALESCE(?, thread_id),
                    active = ?,
                    last_synced = ?
                WHERE user_id = ?
            """, (
                str(thread_id) if thread_id else None,
                int(active),
                now,
                str(user_id)
            ))

        else:
            db.execute("""
                INSERT INTO bans (
                    user_id,
                    thread_id,
                    active,
                    first_detected,
                    last_synced
                )
                VALUES (?, ?, ?, ?, ?)
            """, (
                str(user_id),
                str(thread_id) if thread_id else None,
                int(active),
                now,
                now
            ))


def get_all_bans():
    with get_connection() as db:
        return db.execute(
            "SELECT * FROM bans"
        ).fetchall()


def delete_ban(user_id):
    with get_connection() as db:
        db.execute(
            "DELETE FROM bans WHERE user_id = ?",
            (str(user_id),)
        )
