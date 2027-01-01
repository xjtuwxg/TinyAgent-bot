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
from .docs import CLOSED, MAX_OUTGOING, Library, find_in, pages_of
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
        "name": "file_send",
        "description": "Send a file or picture into this chat; it is delivered together with your reply, "
                       "so say in the reply what you are sending. `ref` is a path from the transcript "
                       "(a \"[file: …]\" or \"[image: …]\" line), a file you made in your working folder, "
                       "or a library document as \"#3\" (its original file; \"#3/2\" for its second). "
                       "Nothing else on this machine can be sent. Use it when someone asks for the file "
                       "itself — the policy PDF, that photo again, the table you made — not to show text "
                       "you could simply write.",
        "inputSchema": {
            "type": "object",
            "properties": {"ref": {"type": "string"},
                           "caption": {"type": "string", "description": "A few words shown with the file."}},
            "required": ["ref"],
        },
    },
    {
        "name": "doc_list",
        "description": "The documents kept in the library (insurance policies, contracts, warranties), "
                       "each with its id, kind, end date and a page of key points. Start here for any "
                       "question a kept document could answer.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "doc_read",
        "description": "Read a document's text. `ref` is a library id, or the path of a file someone "
                       "just sent (the `[file: path]` line in the transcript). Long texts come in "
                       "numbered pages: ask for `page`. Or give `find` (a few words) to get only the "
                       "passages that mention them — the quick way to a clause in a long policy.",
        "inputSchema": {
            "type": "object",
            "properties": {"ref": {"type": "string"}, "page": {"type": "integer"}, "find": {"type": "string"}},
            "required": ["ref"],
        },
    },
    {
        "name": "doc_save",
        "description": "Keep document(s) someone sent in the library. `files`: the path(s) from the "
                       "transcript — several when one document came as several files or photos. "
                       "`title`: what it is and whose (e.g. 'Delta Dental PPO 2027 — the Wang family'). "
                       "`kind`: one word such as home, auto, health, dental, vision, contract. "
                       "`summary`: the page of key points you would want at hand later, written after "
                       "reading the document — for an insurance policy: insurer, plan name, who is "
                       "covered, policy and group numbers, the network's name, deductible, copays and "
                       "coinsurance, out-of-pocket maximum, annual and frequency limits, what is not "
                       "covered, how to claim, phone numbers, start and end dates. `expires`: the end "
                       "date (YYYY-MM-DD) when there is one. `text`: only for photos or scans that "
                       "doc_read could not read — what the pages say, in full. Mention an end date "
                       "worth a reminder to the person rather than scheduling anything unasked.",
        "inputSchema": {
            "type": "object",
            "properties": {"files": {"type": "array", "items": {"type": "string"}},
                           "title": {"type": "string"}, "kind": {"type": "string"},
                           "summary": {"type": "string"}, "expires": {"type": "string"},
                           "text": {"type": "string"}},
            "required": ["files", "title", "summary"],
        },
    },
    {
        "name": "doc_update",
        "description": "Change a kept document's title, kind, key points or end date by id. Give only "
                       "what changes.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "integer"}, "title": {"type": "string"}, "kind": {"type": "string"},
                           "summary": {"type": "string"}, "expires": {"type": "string"}},
            "required": ["id"],
        },
    },
    {
        "name": "doc_delete",
        "description": "Remove a document from the library by id, files included. Only when asked to.",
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
    def __init__(self, cfg: Config, store: Store, conv_id: int, actor: str, chat_id: str = ""):
        self.cfg, self.store, self.conv_id, self.actor = cfg, store, conv_id, actor
        self.chat_id, self.library = chat_id, Library(cfg, store)

    def call(self, name: str, args: dict) -> str:
        fn = getattr(self, "t_" + name, None)
        if fn is None:
            raise ValueError(f"unknown tool {name}")
        # Reading a file that was just sent is ordinary chat; the library itself is not.
        just_sent = name == "doc_read" and not str(args.get("ref", "")).strip().lstrip("#").isdigit()
        if name.startswith("doc_") and not just_sent and not self.library.open_in(self.chat_id):
            raise ValueError(CLOSED)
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

    def t_file_send(self, ref: str, caption: str = "") -> str:
        if not self.chat_id:
            raise ValueError("there is no chat to send a file to here")
        path, name = self.library.sendable(ref, self.chat_id)
        if len(self.store.queued_files(self.chat_id)) >= MAX_OUTGOING:
            raise ValueError(f"at most {MAX_OUTGOING} files go out with one reply")
        self.store.queue_file(self.chat_id, str(path), name, " ".join(str(caption).split())[:300])
        return f"{name} will be sent to the chat together with your reply"

    def t_doc_list(self) -> str:
        rows = self.store.docs()
        return "\n\n".join(format_doc(r) + (f"\n{r['summary']}" if r["summary"] else "")
                           for r in rows) or "the library is empty"

    def t_doc_read(self, ref: str, page: int = 1, find: str = "") -> str:
        ref = str(ref).strip()
        if ref.lstrip("#").isdigit():
            row = self.store.doc(int(ref.lstrip("#")))
            if row is None:
                return f"no document #{ref.lstrip('#')}"
            head, text = format_doc(row), self.library.text(row["id"])
        else:
            head, text = ref, self.library.upload_text(ref)
            if not text:
                return (f"{ref}: no text could be read from this file (a scan or a picture?). "
                        "Look at the file itself if you can.")
        if find.strip():
            return f"{head}\n\n" + (find_in(text, find) or f"nothing about “{find}” in this document")
        pages = pages_of(text)
        number = min(max(int(page or 1), 1), len(pages))
        return f"{head} — page {number} of {len(pages)}\n\n{pages[number - 1]}"

    def t_doc_save(self, files: list[str], title: str, summary: str = "", kind: str = "",
                   expires: str = "", text: str = "") -> str:
        if isinstance(files, str):
            files = [files]
        doc_id = self.library.save(files, title, kind, summary, expires, text, self.actor)
        return f"kept as {format_doc(self.store.doc(doc_id))}"

    def t_doc_update(self, id: int, title: str | None = None, kind: str | None = None,
                     summary: str | None = None, expires: str | None = None) -> str:
        fields = {"title": title and title.strip()[:200], "kind": kind and kind.strip()[:40],
                  "summary": summary and summary.strip()}
        fields = {k: v for k, v in fields.items() if v}
        if expires is not None:
            fields["expires"] = clean_due(expires)[:10]
        if not self.store.update_doc(int(id), **fields):
            return f"no document #{id}, or nothing to change"
        return f"changed: {format_doc(self.store.doc(int(id)))}"

    def t_doc_delete(self, id: int) -> str:
        return f"removed document #{id}" if self.library.delete(int(id)) else f"no document #{id}"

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


def format_doc(row) -> str:
    bits = [f"#{row['id']}", f"[{row['kind']}]" if row["kind"] else "", row["title"],
            f"(ends {row['expires']})" if row["expires"] else "",
            f"— {len(pages_of('x' * row['chars']))} page(s) of text"]
    return " ".join(b for b in bits if b)


def format_tasks(store: Store, cfg: Config, conv_id: int) -> str:
    lines = []
    for t in store.tasks(conv_id):
        when = f"cron {t['cron']}, next {fmt_time(t['next_run'], cfg.tz)}" if t["cron"] \
            else f"once at {fmt_time(t['next_run'], cfg.tz)}"
        lines.append(f"#{t['id']} ({t['mode']}, {when}) {t['prompt']}")
    return "\n".join(lines)


def serve(cfg: Config, conv_id: int, actor: str, stdin=None, stdout=None, chat_id: str = "") -> None:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    tools = Tools(cfg, Store(cfg.db_path), conv_id, actor, chat_id)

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
