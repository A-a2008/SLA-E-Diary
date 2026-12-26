import json
import sqlite3
import threading
import time
from typing import Optional


class BotStateStore:
    """Thread-safe SQLite state store for update offset and pending drafts."""

    def __init__(self, db_path: str = 'bot_state.db'):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                '''
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                '''
            )
            conn.execute(
                '''
                CREATE TABLE IF NOT EXISTS pending_flows (
                    chat_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                '''
            )
            conn.commit()

    def get_last_update_id(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = 'last_update_id'"
            ).fetchone()
            return int(row['value']) if row else 0

    def set_last_update_id(self, update_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                '''
                INSERT INTO meta (key, value) VALUES ('last_update_id', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                ''',
                (str(int(update_id)),),
            )
            conn.commit()

    def get_pending(self, chat_id: str) -> Optional[dict]:
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                'SELECT state, payload_json, expires_at FROM pending_flows WHERE chat_id = ?',
                (str(chat_id),),
            ).fetchone()
            if not row:
                return None
            if row['expires_at'] < now:
                conn.execute('DELETE FROM pending_flows WHERE chat_id = ?', (str(chat_id),))
                conn.commit()
                return None
            return {
                'state': row['state'],
                'payload': json.loads(row['payload_json']),
                'expires_at': row['expires_at'],
            }

    def set_pending(self, chat_id: str, state: str, payload: dict, ttl_seconds: int = 900) -> None:
        now = time.time()
        expires_at = now + ttl_seconds
        with self._lock, self._connect() as conn:
            conn.execute(
                '''
                INSERT INTO pending_flows (chat_id, state, payload_json, expires_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    state = excluded.state,
                    payload_json = excluded.payload_json,
                    expires_at = excluded.expires_at,
                    updated_at = excluded.updated_at
                ''',
                (str(chat_id), state, json.dumps(payload), expires_at, now),
            )
            conn.commit()

    def clear_pending(self, chat_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute('DELETE FROM pending_flows WHERE chat_id = ?', (str(chat_id),))
            conn.commit()
