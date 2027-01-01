"""SQLite storage. One file; safe to open from several processes (WAL).

A *chat* is a place messages arrive from (a WhatsApp DM, a group, a CLI
session). A *conversation* is the unit of shared context: transcript, memories
and scheduled tasks. Normally one chat maps to one conversation; /join points
several chats at the same conversation.

Inside a conversation, *topics* split the transcript: every message belongs
to the topic that was active when it arrived ('' is the main one), and the
model only sees the active topic. Memories and tasks span all topics.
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
CREATE TABLE IF NOT EXISTS topics (
    conv_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    summary_upto INTEGER NOT NULL DEFAULT 0,
    cutoff REAL NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    PRIMARY KEY (conv_id, name)
);
CREATE TABLE IF NOT EXISTS docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    expires TEXT NOT NULL DEFAULT '',
    files TEXT NOT NULL DEFAULT '[]',
    chars INTEGER NOT NULL DEFAULT 0,
    added_by TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    due TEXT NOT NULL DEFAULT '',
    who TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    done REAL,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS mail_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    subject TEXT NOT NULL,
    date TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    attachments TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    caption TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL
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
            # Columns added after the first release.
            for table, column in (("messages", "topic"), ("conversations", "topic")):
                have = [r["name"] for r in db.execute(f"PRAGMA table_info({table})")]
                if column not in have:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            # Whether the document library is open in a chat: NULL until decided.
            if "docs" not in [r["name"] for r in db.execute("PRAGMA table_info(chats)")]:
                try:
                    db.execute("ALTER TABLE chats ADD COLUMN docs INTEGER")
                except sqlite3.OperationalError:
                    pass   # another process of ours added it a moment ago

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
        """Hide everything said so far in the active topic from the model."""
        topic = self.current_topic(conv_id)
        if topic:
            self._run("UPDATE topics SET cutoff = ?, summary = '', summary_upto = 0"
                      " WHERE conv_id = ? AND name = ?", time.time(), conv_id, topic)
        else:
            self._run("UPDATE conversations SET cutoff = ? WHERE id = ?", time.time(), conv_id)

    # --- topics ------------------------------------------------------------
    def current_topic(self, conv_id: int) -> str:
        row = self._one("SELECT topic FROM conversations WHERE id = ?", conv_id)
        return row["topic"] if row else ""

    def set_topic(self, conv_id: int, name: str) -> None:
        if name and self.topic(conv_id, name) is None:
            self._run("INSERT INTO topics (conv_id, name, created) VALUES (?, ?, ?)",
                      conv_id, name, time.time())
        self._run("UPDATE conversations SET topic = ? WHERE id = ?", name, conv_id)

    def topic(self, conv_id: int, name: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM topics WHERE conv_id = ? AND name = ?", conv_id, name)

    def topics(self, conv_id: int) -> list[sqlite3.Row]:
        return self._all(
            "SELECT t.*,"
            " (SELECT COUNT(*) FROM messages m WHERE m.conv_id = t.conv_id AND m.topic = t.name) AS messages,"
            " (SELECT MAX(ts) FROM messages m WHERE m.conv_id = t.conv_id AND m.topic = t.name) AS last_ts"
            " FROM topics t WHERE t.conv_id = ? ORDER BY COALESCE(last_ts, t.created) DESC", conv_id)

    def delete_topic(self, conv_id: int, name: str) -> bool:
        """Forget the topic; its messages stay in the archive, searchable."""
        if self.current_topic(conv_id) == name:
            self.set_topic(conv_id, "")
        return self._run("DELETE FROM topics WHERE conv_id = ? AND name = ?", conv_id, name) > 0

    def set_topic_summary(self, conv_id: int, name: str, summary: str, upto: int) -> None:
        self._run("UPDATE topics SET summary = ?, summary_upto = ? WHERE conv_id = ? AND name = ?",
                  summary, upto, conv_id, name)

    def topic_messages(self, conv_id: int, name: str, after_id: int, limit: int) -> list[sqlite3.Row]:
        row = self.topic(conv_id, name)
        return self._all(
            "SELECT * FROM messages WHERE conv_id = ? AND topic = ? AND id > ? AND ts > ?"
            " ORDER BY id DESC LIMIT ?", conv_id, name, after_id, row["cutoff"] if row else 0, limit,
        )[::-1]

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
            "INSERT INTO messages (conv_id, chat_id, role, sender, text, ts, topic)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            conv_id, chat_id, role, sender, text, time.time(), self.current_topic(conv_id),
        )

    def recent_messages(self, conv_id: int, limit: int) -> list[sqlite3.Row]:
        """The newest messages of the active topic that the model may see."""
        conv = self.conversation(conv_id)
        topic = conv["topic"] if conv else ""
        if topic:
            row = self.topic(conv_id, topic)
            cutoff = row["cutoff"] if row else 0
        else:
            cutoff = conv["cutoff"] if conv else 0
        rows = self._all(
            "SELECT * FROM messages WHERE conv_id = ? AND topic = ? AND ts > ? ORDER BY id DESC LIMIT ?",
            conv_id, topic, cutoff, limit,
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

    def messages_from(self, sender: str, since: float) -> list[sqlite3.Row]:
        """What one sender wrote in any conversation since a time, oldest first."""
        return self._all("SELECT * FROM messages WHERE sender = ? AND ts >= ? ORDER BY id", sender, since)

    def conversations(self) -> list[sqlite3.Row]:
        return self._all(
            "SELECT c.id, c.backend, c.cutoff,"
            " (SELECT COUNT(*) FROM messages m WHERE m.conv_id = c.id) AS messages,"
            " (SELECT MAX(ts) FROM messages m WHERE m.conv_id = c.id) AS last_ts,"
            " (SELECT COUNT(*) FROM memories x WHERE x.conv_id = c.id) AS memories,"
            " (SELECT COUNT(*) FROM tasks t WHERE t.conv_id = c.id AND t.next_run IS NOT NULL) AS tasks"
            " FROM conversations c ORDER BY last_ts DESC"
        )

    def totals(self, since: float) -> dict:
        """Figures for the overview page: what went out since `since`, and how much is remembered."""
        sent = self._one("SELECT COUNT(*) AS n, COUNT(DISTINCT conv_id) AS c FROM messages"
                         " WHERE role = 'assistant' AND ts >= ?", since)
        return {"sent_today": sent["n"], "sessions_today": sent["c"],
                "memories": self._one("SELECT COUNT(*) AS n FROM memories")["n"]}

    def upcoming_tasks(self, limit: int = 5) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM tasks WHERE next_run IS NOT NULL ORDER BY next_run LIMIT ?", limit)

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

    def tasks_between(self, start: float, end: float) -> list[sqlite3.Row]:
        """Tasks of every conversation that fire in a stretch of time, soonest first."""
        return self._all("SELECT * FROM tasks WHERE next_run IS NOT NULL AND next_run > ? AND next_run <= ?"
                         " ORDER BY next_run", start, end)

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

    # --- mail waiting to be summarised and posted ---------------------------
    def queue_mail(self, rule_id: str, sender: str, subject: str, date: str, body: str, attachments: str) -> int:
        return self._run(
            "INSERT INTO mail_queue (rule_id, sender, subject, date, body, attachments, ts)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)", rule_id, sender, subject, date, body, attachments, time.time())

    def queued_mail(self, rule_id: str) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM mail_queue WHERE rule_id = ? ORDER BY id", rule_id)

    def queued_counts(self) -> dict[str, int]:
        return {r["rule_id"]: r["n"] for r in
                self._all("SELECT rule_id, COUNT(*) AS n FROM mail_queue GROUP BY rule_id")}

    def delete_queued(self, ids: list[int]) -> None:
        for mail_id in ids:
            self._run("DELETE FROM mail_queue WHERE id = ?", mail_id)

    def delete_queued_rule(self, rule_id: str) -> None:
        self._run("DELETE FROM mail_queue WHERE rule_id = ?", rule_id)

    # --- the document library ----------------------------------------------
    def set_chat_docs(self, chat_id: str, on: bool) -> None:
        self._run("UPDATE chats SET docs = ? WHERE chat_id = ?", 1 if on else 0, chat_id)

    def add_doc(self, title: str, kind: str, summary: str, expires: str, added_by: str) -> int:
        return self._run("INSERT INTO docs (title, kind, summary, expires, added_by, created)"
                         " VALUES (?, ?, ?, ?, ?, ?)", title, kind, summary, expires, added_by, time.time())

    def doc(self, doc_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM docs WHERE id = ?", doc_id)

    def docs(self) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM docs ORDER BY kind, title, id")

    def update_doc(self, doc_id: int, **fields) -> bool:
        fields = {k: v for k, v in fields.items()
                  if k in ("title", "kind", "summary", "expires", "files", "chars")}
        if not fields or self.doc(doc_id) is None:
            return False
        self._run(f"UPDATE docs SET {', '.join(k + ' = ?' for k in fields)} WHERE id = ?",
                  *fields.values(), doc_id)
        return True

    def delete_doc(self, doc_id: int) -> None:
        self._run("DELETE FROM docs WHERE id = ?", doc_id)

    # --- the list ----------------------------------------------------------
    # One list per agent, shared by all its chats: dated events and things to
    # do. `due` is '' or a local 'YYYY-MM-DD' or 'YYYY-MM-DDTHH:MM'.
    def add_item(self, title: str, due: str = "", who: str = "", source: str = "") -> int:
        return self._run("INSERT INTO items (title, due, who, source, created) VALUES (?, ?, ?, ?, ?)",
                         title, due, who, source, time.time())

    def item(self, item_id: int) -> sqlite3.Row | None:
        return self._one("SELECT * FROM items WHERE id = ?", item_id)

    def items(self, done_since: float | None = None) -> list[sqlite3.Row]:
        """Open entries, soonest first and undated last; then those ticked off since `done_since`."""
        rows = self._all("SELECT * FROM items WHERE done IS NULL ORDER BY due = '', due, id")
        if done_since is not None:
            rows += self._all("SELECT * FROM items WHERE done >= ? ORDER BY done DESC", done_since)
        return rows

    def find_item(self, title: str, due: str) -> sqlite3.Row | None:
        return self._one("SELECT * FROM items WHERE done IS NULL AND lower(title) = lower(?) AND due = ?",
                         title, due)

    def update_item(self, item_id: int, **fields) -> bool:
        fields = {k: v for k, v in fields.items() if k in ("title", "due", "who", "done")}
        if not fields or self.item(item_id) is None:
            return False
        self._run(f"UPDATE items SET {', '.join(k + ' = ?' for k in fields)} WHERE id = ?",
                  *fields.values(), item_id)
        return True

    def delete_item(self, item_id: int) -> bool:
        found = self.item(item_id) is not None
        self._run("DELETE FROM items WHERE id = ?", item_id)
        return found

    # --- files waiting to go out with the next reply ---------------------------
    def queue_file(self, chat_id: str, path: str, name: str, caption: str = "") -> int:
        return self._run("INSERT INTO outbox (chat_id, path, name, caption, ts) VALUES (?, ?, ?, ?, ?)",
                         chat_id, path, name, caption, time.time())

    def queued_files(self, chat_id: str) -> list[sqlite3.Row]:
        return self._all("SELECT * FROM outbox WHERE chat_id = ? ORDER BY id", chat_id)

    def take_files(self, chat_id: str) -> list[sqlite3.Row]:
        rows = self.queued_files(chat_id)
        self._run("DELETE FROM outbox WHERE chat_id = ?", chat_id)
        return rows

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

    def kv_prefix(self, prefix: str) -> list[tuple[str, str]]:
        rows = self._all("SELECT key, value FROM kv WHERE substr(key, 1, ?) = ? ORDER BY key",
                         len(prefix), prefix)
        return [(r["key"], r["value"]) for r in rows]

    def kv_delete(self, key: str) -> None:
        self._run("DELETE FROM kv WHERE key = ?", key)
