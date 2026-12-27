"""SQLite storage. One file; safe to open from several processes (WAL).

A *chat* is a place messages arrive from (a WhatsApp DM, a group, a CLI
session). A *conversation* is the unit of shared context: transcript, memories
and scheduled tasks. Normally one chat maps to one conversation; /join points
several chats at the same conversation.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL DEFAULT '',
    backend TEXT NOT NULL DEFAULT '',
    cutoff REAL NOT NULL DEFAULT 0,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    chat_id TEXT PRIMARY KEY,
    conv_id INTEGER NOT NULL,
    home_conv_id INTEGER NOT NULL,
    mode TEXT NOT NULL DEFAULT 'trigger',
    enabled INTEGER NOT NULL DEFAULT 1,
    name TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conv_id INTEGER NOT NULL,
    chat_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    sender TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_conv ON messages (conv_id, id);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conv_id INTEGER NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conv_id INTEGER NOT NULL,
    creator TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'agent',
    prompt TEXT NOT NULL,
    cron TEXT NOT NULL DEFAULT '',
    next_run REAL,
    last_run REAL,
    failures INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    ts REAL NOT NULL
);
"""


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self._local = threading.local()
        with self.db as db:
            db.executescript(SCHEMA)

    @property
    def db(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def _all(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.db.execute(sql, args).fetchall()

    def _one(self, sql: str, *args) -> sqlite3.Row | None:
        return self.db.execute(sql, args).fetchone()

    def _run(self, sql: str, *args) -> int:
        with self.db as db:
            cur = db.execute(sql, args)
            return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount

    # --- conversations & chats -------------------------------------------
    def new_conversation(self, title: str = "") -> int:
        return self._run("INSERT INTO conversations (title, created) VALUES (?, ?)", title, time.time())

    def conversation(self, conv_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM conversations WHERE id = ?", conv_id)

    def set_backend(self, conv_id: int, backend: str) -> None:
        self._run("UPDATE conversations SET backend = ? WHERE id = ?", backend, conv_id)

    def set_cutoff(self, conv_id: int) -> None:
        self._run("UPDATE conversations SET cutoff = ? WHERE id = ?", time.time(), conv_id)

    def chat(self, chat_id: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM chats WHERE chat_id = ?", chat_id)

    def enable_chat(self, chat_id: str, mode: str, name: str = "") -> sqlite3.Row:
        row = self.chat(chat_id)
        if row is None:
            conv_id = self.new_conversation(name)
            self._run(
                "INSERT INTO chats (chat_id, conv_id, home_conv_id, mode, enabled, name, created)"
                " VALUES (?, ?, ?, ?, 1, ?, ?)",
                chat_id, conv_id, conv_id, mode, name, time.time(),
            )
        else:
            self._run("UPDATE chats SET enabled = 1, mode = ? WHERE chat_id = ?", mode, chat_id)
        return self.chat(chat_id)

    def disable_chat(self, chat_id: str) -> None:
        self._run("UPDATE chats SET enabled = 0 WHERE chat_id = ?", chat_id)

    def link_chat(self, chat_id: str, conv_id: int) -> None:
        self._run("UPDATE chats SET conv_id = ? WHERE chat_id = ?", conv_id, chat_id)

    def unlink_chat(self, chat_id: str) -> None:
        self._run("UPDATE chats SET conv_id = home_conv_id WHERE chat_id = ?", chat_id)

    def chats_of(self, conv_id: int) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM chats WHERE conv_id = ? AND enabled = 1", conv_id)

    def all_chats(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM chats ORDER BY created")

    # --- messages ----------------------------------------------------------
    def add_message(self, conv_id: int, role: str, sender: str, text: str, chat_id: str = "") -> int:
        return self._run(
            "INSERT INTO messages (conv_id, chat_id, role, sender, text, ts) VALUES (?, ?, ?, ?, ?, ?)",
            conv_id, chat_id, role, sender, text, time.time(),
        )

    def recent_messages(self, conv_id: int, limit: int) -> list[sqlite3.Row]:
        conv = self.conversation(conv_id)
        cutoff = conv["cutoff"] if conv else 0
        rows = self._all(
            "SELECT * FROM messages WHERE conv_id = ? AND ts > ? ORDER BY id DESC LIMIT ?",
            conv_id, cutoff, limit,
        )
        return rows[::-1]

    def last_message_ts(self, conv_id: int) -> float | None:
        row = self._one("SELECT MAX(ts) AS ts FROM messages WHERE conv_id = ?", conv_id)
        return row["ts"] if row else None

    def messages(self, conv_id: int, limit: int) -> list[sqlite3.Row]:
        """The last `limit` messages regardless of /new — for inspection, not for the model."""
        return self._all(
            "SELECT * FROM messages WHERE conv_id = ? ORDER BY id DESC LIMIT ?", conv_id, limit
        )[::-1]

    def conversations(self) -> list[sqlite3.Row]:
        return self._all(
            "SELECT c.id, c.backend, c.cutoff,"
            " (SELECT COUNT(*) FROM messages m WHERE m.conv_id = c.id) AS messages,"
            " (SELECT MAX(ts) FROM messages m WHERE m.conv_id = c.id) AS last_ts,"
            " (SELECT COUNT(*) FROM memories x WHERE x.conv_id = c.id) AS memories,"
            " (SELECT COUNT(*) FROM tasks t WHERE t.conv_id = c.id AND t.next_run IS NOT NULL) AS tasks"
            " FROM conversations c ORDER BY last_ts DESC"
        )

    def search_messages(self, conv_id: int, query: str, limit: int = 20) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM messages WHERE conv_id = ? AND text LIKE ? ORDER BY id DESC LIMIT ?",
            conv_id, f"%{query}%", limit,
        )[::-1]

    # --- memories ----------------------------------------------------------
    def add_memory(self, conv_id: int, author: str, text: str) -> int:
        return self._run(
            "INSERT INTO memories (conv_id, author, text, ts) VALUES (?, ?, ?, ?)",
            conv_id, author, text, time.time(),
        )

    def memories(self, conv_id: int, query: str = "") -> list[sqlite3.Row]:
        if query:
            return self._all(
                "SELECT * FROM memories WHERE conv_id = ? AND text LIKE ? ORDER BY id",
                conv_id, f"%{query}%",
            )
        return self._all("SELECT * FROM memories WHERE conv_id = ? ORDER BY id", conv_id)

    def delete_memory(self, conv_id: int, memory_id: int) -> bool:
        return self._run("DELETE FROM memories WHERE conv_id = ? AND id = ?", conv_id, memory_id) > 0

    # --- tasks -------------------------------------------------------------
    def add_task(self, conv_id: int, creator: str, mode: str, prompt: str, cron: str, next_run: float) -> int:
        return self._run(
            "INSERT INTO tasks (conv_id, creator, mode, prompt, cron, next_run, created)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            conv_id, creator, mode, prompt, cron, next_run, time.time(),
        )

    def tasks(self, conv_id: int) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM tasks WHERE conv_id = ? AND next_run IS NOT NULL ORDER BY next_run", conv_id
        )

    def due_tasks(self, now: float) -> list[sqlite3.Row]:
        return self._all(
            "SELECT * FROM tasks WHERE next_run IS NOT NULL AND next_run <= ? ORDER BY next_run", now
        )

    def claim_task(self, task_id: int, expected_next: float, new_next: float | None) -> bool:
        """Atomically move a due task forward so two schedulers never both run it."""
        return self._run(
            "UPDATE tasks SET next_run = ?, last_run = ? WHERE id = ? AND next_run = ?",
            new_next, time.time(), task_id, expected_next,
        ) > 0

    def set_task_next(self, task_id: int, next_run: float | None, failures: int) -> None:
        self._run("UPDATE tasks SET next_run = ?, failures = ? WHERE id = ?", next_run, failures, task_id)

    def delete_task(self, conv_id: int, task_id: int) -> bool:
        return self._run("DELETE FROM tasks WHERE conv_id = ? AND id = ?", conv_id, task_id) > 0

    # --- key/value ---------------------------------------------------------
    def kv_set(self, key: str, value: str) -> None:
        self._run(
            "INSERT INTO kv (key, value, ts) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value, ts = excluded.ts",
            key, value, time.time(),
        )

    def kv_get(self, key: str, max_age: float | None = None) -> str | None:
        row = self._one("SELECT value, ts FROM kv WHERE key = ?", key)
        if row is None or (max_age is not None and time.time() - row["ts"] > max_age):
            return None
        return row["value"]

    def kv_delete(self, key: str) -> None:
        self._run("DELETE FROM kv WHERE key = ?", key)
