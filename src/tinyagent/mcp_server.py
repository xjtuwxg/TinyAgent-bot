"""A minimal MCP stdio server giving the model memory and scheduling tools.

The backend CLI (claude / codex) spawns this as `python -m tinyagent mcp
--conv N --actor NAME` for the duration of one reply. It talks newline
delimited JSON-RPC 2.0 and writes straight to the shared SQLite file; the
daemon's scheduler picks new tasks up on its next tick.
"""

from __future__ import annotations

import json
import sys
import time

from . import __version__
from .config import Config
from .schedule import clean_due, first_run, fmt_due, fmt_time
from .store import Store

TOOLS = [
    {
        "name": "memory_save",
        "description": "Save a durable fact to this conversation's long-term memory. Use for "
                       "preferences, people, plans, decisions — things worth knowing in future chats. "
                       "Write it self-contained, including who it is about.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "The fact to remember."}},
            "required": ["text"],
        },
    },
    {
        "name": "memory_search",
        "description": "Search long-term memories by substring. Empty query lists all of them.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
    },
    {
        "name": "memory_delete",
        "description": "Delete a memory by its id (when it is wrong or outdated).",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
        },
    },
    {
        "name": "task_create",
        "description": "Schedule something for later. Give exactly one of `cron` (recurring, 5-field "
                       "cron in the local timezone), `at` (one-off, ISO local datetime like "
                       "2027-01-31T09:00) or `in_minutes` (one-off, relative). mode='message' sends "
                       "`prompt` verbatim as a reminder; mode='agent' runs `prompt` as an instruction "
                       "to you at that time and sends your answer (use it when fresh work is needed, "
                       "e.g. 'summarize today's news').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "mode": {"type": "string", "enum": ["message", "agent"]},
                "cron": {"type": "string"},
                "at": {"type": "string"},
                "in_minutes": {"type": "number"},
            },
            "required": ["prompt", "mode"],
        },
    },
    {
        "name": "task_list",
        "description": "List this conversation's pending scheduled tasks.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "task_cancel",
        "description": "Cancel a scheduled task by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
        },
    },
    {
        "name": "todo_add",
        "description": "Add an entry to the shared list of dated events and things to do. There is "
                       "one list for all chats of this agent. `due` is a local date (2027-01-31) or "
                       "date and time (2027-01-31T09:00); leave it out for something with no date. "
                       "`who` is the person it concerns, when that is known. An entry does not "
                       "remind anyone by itself — use task_create as well when a reminder is wanted.",
        "inputSchema": {
            "type": "object",
            "properties": {"title": {"type": "string"}, "due": {"type": "string"}, "who": {"type": "string"}},
            "required": ["title"],
        },
    },
    {
        "name": "todo_list",
        "description": "Show the shared list: open entries, soonest first. With done=true, also "
                       "those ticked off in the last 30 days.",
        "inputSchema": {"type": "object", "properties": {"done": {"type": "boolean"}}},
    },
    {
        "name": "todo_done",
        "description": "Tick an entry off by id (undo=true opens it again).",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}, "undo": {"type": "boolean"}},
            "required": ["id"],
        },
    },
    {
        "name": "todo_update",
        "description": "Change an entry's title, date or person by id. Give only what changes; "
                       "due='' removes the date.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}, "title": {"type": "string"},
                           "due": {"type": "string"}, "who": {"type": "string"}},
            "required": ["id"],
        },
    },
    {
        "name": "todo_delete",
        "description": "Remove an entry by id (for mistakes; use todo_done for things that are finished).",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
        },
    },
    {
        "name": "history_search",
        "description": "Search older messages of this conversation by substring (the prompt only "
                       "contains the most recent ones).",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
]


class Tools:
    def __init__(self, cfg: Config, store: Store, conv_id: int, actor: str):
        self.cfg, self.store, self.conv_id, self.actor = cfg, store, conv_id, actor

    def call(self, name: str, args: dict) -> str:
        fn = getattr(self, "t_" + name, None)
        if fn is None:
            raise ValueError(f"unknown tool {name}")
        return fn(**args)

    def t_memory_save(self, text: str) -> str:
        mid = self.store.add_memory(self.conv_id, self.actor, text.strip())
        return f"saved memory #{mid}"

    def t_memory_search(self, query: str = "") -> str:
        rows = self.store.memories(self.conv_id, query)
        return "\n".join(f"#{r['id']} [{r['author']}] {r['text']}" for r in rows) or "no memories found"

    def t_memory_delete(self, id: int) -> str:
        return f"deleted memory #{id}" if self.store.delete_memory(self.conv_id, int(id)) else f"no memory #{id}"

    def t_task_create(self, prompt: str, mode: str = "agent", cron: str = "", at: str = "",
                      in_minutes: float | None = None) -> str:
        if mode not in ("message", "agent"):
            raise ValueError("mode must be 'message' or 'agent'")
        next_run = first_run(self.cfg.tz, cron=cron, at=at, in_minutes=in_minutes)
        tid = self.store.add_task(self.conv_id, self.actor, mode, prompt.strip(), cron, next_run)
        kind = f"recurring ({cron})" if cron else "one-off"
        return f"created {kind} task #{tid}; next run {fmt_time(next_run, self.cfg.tz)}"

    def t_task_list(self) -> str:
        return format_tasks(self.store, self.cfg, self.conv_id) or "no scheduled tasks"

    def t_task_cancel(self, id: int) -> str:
        return f"cancelled task #{id}" if self.store.delete_task(self.conv_id, int(id)) else f"no task #{id}"

    def t_todo_add(self, title: str, due: str = "", who: str = "") -> str:
        title, due = title.strip(), clean_due(due)
        if not title:
            raise ValueError("title is empty")
        same = self.store.find_item(title, due)
        if same:
            return f"already on the list as #{same['id']}"
        iid = self.store.add_item(title, due, who.strip(), self.actor)
        return f"added #{iid}: {format_item(self.store.item(iid))}"

    def t_todo_list(self, done: bool = False) -> str:
        rows = self.store.items(time.time() - 30 * 86400 if done else None)
        return "\n".join(format_item(r) for r in rows) or "the list is empty"

    def t_todo_done(self, id: int, undo: bool = False) -> str:
        if not self.store.update_item(int(id), done=None if undo else time.time()):
            return f"no entry #{id}"
        return f"{'reopened' if undo else 'ticked off'}: {format_item(self.store.item(int(id)))}"

    def t_todo_update(self, id: int, title: str | None = None, due: str | None = None,
                      who: str | None = None) -> str:
        fields = {}
        if title is not None and title.strip():
            fields["title"] = title.strip()
        if due is not None:
            fields["due"] = clean_due(due)
        if who is not None:
            fields["who"] = who.strip()
        if not self.store.update_item(int(id), **fields):
            return f"no entry #{id}, or nothing to change"
        return f"changed: {format_item(self.store.item(int(id)))}"

    def t_todo_delete(self, id: int) -> str:
        return f"removed entry #{id}" if self.store.delete_item(int(id)) else f"no entry #{id}"

    def t_history_search(self, query: str) -> str:
        rows = self.store.search_messages(self.conv_id, query)
        return "\n".join(
            f"[{fmt_time(r['ts'], self.cfg.tz)}] {r['sender'] or r['role']}: {r['text']}" for r in rows
        ) or "nothing found"


def format_item(row) -> str:
    parts = [f"#{row['id']}", "[x]" if row["done"] else "[ ]"]
    if row["due"]:
        parts.append(fmt_due(row["due"]))
    parts.append(row["title"])
    return " ".join(parts) + (f" — {row['who']}" if row["who"] else "")


def format_tasks(store: Store, cfg: Config, conv_id: int) -> str:
    lines = []
    for t in store.tasks(conv_id):
        when = f"cron {t['cron']}, next {fmt_time(t['next_run'], cfg.tz)}" if t["cron"] \
            else f"once at {fmt_time(t['next_run'], cfg.tz)}"
        lines.append(f"#{t['id']} ({t['mode']}, {when}) {t['prompt']}")
    return "\n".join(lines)


def serve(cfg: Config, conv_id: int, actor: str, stdin=None, stdout=None) -> None:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    tools = Tools(cfg, Store(cfg.db_path), conv_id, actor)

    def reply(msg_id, result=None, error=None):
        out = {"jsonrpc": "2.0", "id": msg_id}
        if error is not None:
            out["error"] = error
        else:
            out["result"] = result
        stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        stdout.flush()

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method, msg_id = msg.get("method"), msg.get("id")
        if msg_id is None:  # notification
            continue
        params = msg.get("params") or {}
        if method == "initialize":
            reply(msg_id, {
                "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "tinyagent", "version": __version__},
            })
        elif method == "ping":
            reply(msg_id, {})
        elif method == "tools/list":
            reply(msg_id, {"tools": TOOLS})
        elif method == "tools/call":
            try:
                text = tools.call(params.get("name", ""), params.get("arguments") or {})
                reply(msg_id, {"content": [{"type": "text", "text": text}], "isError": False})
            except Exception as exc:  # report to the model so it can correct itself
                reply(msg_id, {"content": [{"type": "text", "text": f"error: {exc}"}], "isError": True})
        else:
            reply(msg_id, error={"code": -32601, "message": f"method not found: {method}"})
