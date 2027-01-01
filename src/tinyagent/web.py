"""The settings page: a small web UI served by the running agent.

It exists so that nobody has to edit config.toml or remember chat commands:
linking WhatsApp, choosing which chats the agent works in, permissions, email
and a look at what it remembers are all here.

It is reachable only from this machine by default (use `ssh -L`), or from your
own tailnet when `[web] listen = "tailscale"`. Either way every request needs
the access token that `tinyagent web` prints: the page can read conversations
and loosen the agent's permissions, so it is never served without one.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import subprocess
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import __version__, backends, brief, instances, voice
from .channels import LABELS, channel_of
from .docs import MAX_BYTES, Library, receive
from .config import EDITABLE, SECRETS, Config, load_config, save_settings
from .mcp_server import format_tasks
from .schedule import clean_due, fmt_time
from .store import Store

log = logging.getLogger("tinyagent.web")

COOKIE = "tinyagent_token"
IMAGES = (".jpg", ".jpeg", ".png", ".webp")


def token(cfg: Config) -> str:
    """The access token, created on first use and kept in the data directory."""
    path = cfg.home / "web_token"
    try:
        value = path.read_text().strip()
        if value:
            return value
    except OSError:
        pass
    value = secrets.token_urlsafe(24)
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    path.write_text(value + "\n")
    return value


def tailscale_ip() -> str:
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5)
        return out.stdout.split()[0] if out.returncode == 0 and out.stdout.split() else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def tailscale_name() -> str:
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=5)
        return json.loads(out.stdout)["Self"]["DNSName"].rstrip(".") if out.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired, KeyError, ValueError):
        return ""


def addresses(cfg: Config) -> list[str]:
    """Hosts to bind, from the `listen` setting."""
    listen = (cfg.web.listen or "127.0.0.1").strip().lower()
    if listen in ("tailscale", "tailnet"):
        ip = tailscale_ip()
        return ["127.0.0.1"] + ([ip] if ip else [])
    if listen in ("local", "localhost", ""):
        return ["127.0.0.1"]
    if listen in ("0.0.0.0", "all"):   # inside a container, where the port mapping decides who can reach it
        return ["0.0.0.0"]
    return [listen] if listen == "127.0.0.1" else ["127.0.0.1", listen]


def urls(cfg: Config) -> list[str]:
    tok = token(cfg)
    out = [f"http://127.0.0.1:{cfg.web.port}/?token={tok}"]
    if (cfg.web.listen or "").strip().lower() in ("tailscale", "tailnet"):
        host = tailscale_name() or tailscale_ip()
        if host:
            out.append(f"http://{host}:{cfg.web.port}/?token={tok}")
    return out


# Shown to a browser that is not signed in. No script: the form puts the token in the
# address, where the server trades it for a cookie, exactly as the access link does.
SIGN_IN = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>tinyagent</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 256 256'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop offset='0' stop-color='%232dd4bf'/%3E%3Cstop offset='1' stop-color='%234f46e5'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='256' height='256' rx='60' fill='url(%23g)'/%3E%3Cpath d='M72 58h112a30 30 0 0 1 30 30v62a30 30 0 0 1-30 30h-62l-40 32v-32H72a30 30 0 0 1-30-30V88a30 30 0 0 1 30-30z' fill='%23fff'/%3E%3Cpath d='M84 96l30 23-30 23' fill='none' stroke='%234f46e5' stroke-width='15' stroke-linecap='round' stroke-linejoin='round'/%3E%3Crect x='130' y='134' width='46' height='15' rx='7.5' fill='%232dd4bf'/%3E%3C/svg%3E">
<style>
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: #f6f6f3; color: #1b1d22;
         font: 15px/1.55 system-ui, -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; }
  main { width: min(440px, calc(100vw - 32px)); background: #fff; border: 1px solid #e4e4df; border-radius: 14px; padding: 24px; }
  h1 { font-size: 20px; margin: 0 0 6px; } p { margin: 0 0 12px; color: #5b616b; }
  code { display: block; padding: 9px 12px; border-radius: 10px; background: #efefea; color: #1b1d22; margin-bottom: 14px; }
  label { display: block; font-weight: 600; margin-bottom: 4px; }
  input { width: 100%; box-sizing: border-box; min-height: 42px; padding: 8px 11px; border: 1px solid #c9cac4; border-radius: 10px; font: inherit; }
  button { margin-top: 12px; min-height: 42px; padding: 8px 16px; border: 0; border-radius: 10px; background: #4338ca; color: #fff; font: inherit; font-weight: 600; cursor: pointer; }
  @media (prefers-color-scheme: dark) { body { background: #0f1115; color: #eceef2; } main { background: #181b21; border-color: #2a2f38; }
    p { color: #a3acba; } code { background: #232831; color: #eceef2; } input { background: #11141a; color: #eceef2; border-color: #3a404b; } }
</style></head><body><main>
<h1>Sign in to tinyagent · 登录 tinyagent</h1>
<p>This browser is not signed in to this agent. On the machine where it runs, get its private link with:</p>
<p lang="zh-CN">这个浏览器还没有登录这个 agent。在运行它的机器上执行下面的命令，获取它的私密链接：</p>
<code>{command}</code>
<p>Open that link, or paste the part after <b>token=</b> here. · <span lang="zh-CN">打开那个链接，或把 <b>token=</b> 后面的部分粘贴到这里。</span></p>
<form method="get" action="/"><label for="token">Token · 口令</label>
<input id="token" name="token" type="password" autocomplete="off" required>
<button type="submit">Sign in · 登录</button></form>
</main></body></html>
"""


class Hub:
    """What the page needs from the running agent.

    `channels` maps a name ("whatsapp", "telegram", …) to the running channel;
    each offers `state()`, `known_chats()` and `connected`. `mail` may be None.
    """

    def __init__(self, cfg: Config, store: Store, channels: dict | None = None, mail=None, health=None,
                 app=None):
        self.cfg, self.store, self.channels, self.mail = cfg, store, channels or {}, mail
        self.health = health
        self.app = app   # the running agent, for the things only it can do (reading an uploaded file)
        self.started = time.time()

    # --- reading -------------------------------------------------------------
    def state(self) -> dict:
        cfg = self.cfg
        settings = {}
        for key in EDITABLE:
            section, _, name = key.rpartition(".")
            settings[key] = getattr(getattr(cfg, section) if section else cfg, name)
        saved = {key: bool(settings[key]) for key in SECRETS}
        for key in SECRETS:
            settings[key] = ""  # write-only: never sent to the browser
        mail = self.mail
        mail_state = mail.state() if mail else {"accounts": [], "rules": []}
        return {
            "version": __version__,
            "uptime": int(time.time() - self.started),
            "backends": {"installed": backends.available(cfg), "order": backends.order(cfg),
                         "health": self.health.state() if self.health else {},
                         "model_problems": {n: p["model"] for n, p in backends.model_problems.items()}},
            "channels": {name: channel.state() for name, channel in self.channels.items()},
            "settings": settings,
            "saved": saved,
            "mail": mail_state,
            "admin": instances.name_of(cfg.home) == instances.MAIN,
            "instances": [{k: i[k] for k in ("name", "port", "running", "current")}
                          for i in instances.list_instances(cfg.home)],
            "overview": self.overview(),
            "voice": {"installed": voice.installed(), "install": voice.INSTALL},
            "today": datetime.now(cfg.tz).strftime("%Y-%m-%d"),
            "items": [{k: r[k] for k in ("id", "title", "due", "who", "source")} | {"done": bool(r["done"])}
                      for r in self.store.items(time.time() - 14 * 86400)],
            "docs": [{k: r[k] for k in ("id", "title", "kind", "summary", "expires", "added_by")}
                     | {"files": [name.split("-", 2)[-1] for name in json.loads(r["files"] or "[]")],
                        "added": fmt_time(r["created"], cfg.tz)[:10]} for r in self.store.docs()],
            "chats": self.chats(),
            "sessions": [dict(r) | {"last": fmt_time(r["last_ts"], cfg.tz) if r["last_ts"] else ""}
                         for r in self.store.conversations() if r["messages"]],
        }

    def doc_file(self, doc_id: int, number: int) -> tuple[bytes, str, str]:
        """One original file of a kept document: its bytes, content type and name."""
        row = self.store.doc(doc_id)
        names = json.loads(row["files"] or "[]") if row else []
        if not 1 <= number <= len(names):
            raise ValueError("no such file")
        path = self.cfg.docs_dir / names[number - 1]
        kinds = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                 ".txt": "text/plain; charset=utf-8"}
        return path.read_bytes(), kinds.get(path.suffix.lower(), "application/octet-stream"), \
            names[number - 1].split("-", 2)[-1]

    def upload(self, data: bytes, name: str, note: str, chat_id: str) -> dict:
        """A file chosen on the page: hand it to the agent as if the owner had sent it to `chat_id`.

        The agent reads it, files it in the library and says so in that chat, which is
        also where follow-up questions about it can be asked.
        """
        from .core import Incoming
        if self.app is None:
            raise ValueError("the agent is not running")
        if not data:
            raise ValueError("choose a file")
        chat = self.store.chat(chat_id)
        if chat is None or not chat["enabled"] or not chat["docs"]:
            raise ValueError("open the library in a chat first: the agent answers there")
        if not self.app.online(chat_id):
            raise ValueError("that chat is offline right now, so the agent could not answer there")
        path = receive(self.cfg, data, name, f"web{int(time.time() * 1000)}")
        picture = path.lower().endswith(IMAGES)
        note = " ".join(note.split())[:500]
        # Never starts with "/", so a note can not be taken for a command.
        text = ("(From the settings page: the owner uploaded this file to be kept in the document library. "
                "Read it, keep it with its key points, then say briefly what you kept.)"
                + (f"\nThe owner's note: {note}" if note else ""))
        msg = Incoming(chat_id=chat_id, sender="Owner", text=text, is_owner=True, from_me=True,
                       is_group=chat_id.endswith("@g.us") or chat_id.startswith("tg:-"),
                       channel=LABELS[channel_of(chat_id)], chat_name=chat["name"] or "", addressed=True,
                       images=[path] if picture else [], files=[] if picture else [path])
        log.info("a file uploaded on the settings page (%s, %d bytes) goes to %s", Path(path).name, len(data), chat_id)

        def work():
            try:
                self.app.handle(msg)
            except Exception:
                log.exception("the uploaded file %s could not be handled", Path(path).name)
        self.app.background(work)
        return {"chat": chat["name"] or chat_id}

    def overview(self) -> dict:
        cfg, store = self.cfg, self.store
        midnight = datetime.now(cfg.tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        tasks = []
        for task in store.upcoming_tasks():
            where = ", ".join(c["name"] or c["chat_id"] for c in store.chats_of(task["conv_id"]))
            tasks.append({"prompt": task["prompt"][:160], "next": fmt_time(task["next_run"], cfg.tz)[5:16],
                          "cron": task["cron"], "session": task["conv_id"], "where": where})
        return store.totals(midnight) | {"tasks": tasks}

    def chats(self) -> list[dict]:
        """Every place the agent could work: chats the channels know of, plus those already set up."""
        known = {c["chat_id"]: c for c in self.store.all_chats()}
        rows: dict[str, dict] = {}

        def add(chat_id: str, name: str, kind: str) -> None:
            c = known.get(chat_id)
            rows[chat_id] = {
                "chat_id": chat_id, "name": (c["name"] if c and c["name"] else name) or chat_id,
                "kind": kind, "channel": LABELS[channel_of(chat_id)],
                "session": c["conv_id"] if c else None,
                "mode": (c["mode"] if c["enabled"] else "off") if c else "off",
                "docs": bool(c and c["docs"]),
            }

        for channel in self.channels.values():
            for chat in channel.known_chats():
                add(chat["chat_id"], chat["name"], chat["kind"])
        for chat_id, c in known.items():
            if chat_id not in rows and channel_of(chat_id) != "cli":
                kind = "group" if chat_id.endswith("@g.us") or chat_id.startswith("tg:-") else "person"
                add(chat_id, c["name"], kind)
        order = {"self": 0, "group": 1, "person": 2}
        return sorted(rows.values(), key=lambda r: (r["mode"] == "off", order[r["kind"]], r["name"].lower()))

    def session(self, conv_id: int) -> dict:
        store, cfg = self.store, self.cfg
        if store.conversation(conv_id) is None:
            raise ValueError("no such session")
        return {
            "id": conv_id,
            "topic": store.current_topic(conv_id),
            "memories": [{"id": m["id"], "author": m["author"], "text": m["text"],
                          "date": fmt_time(m["ts"], cfg.tz)[:10]} for m in store.memories(conv_id)],
            "tasks": [{"id": t["id"], "mode": t["mode"], "cron": t["cron"], "prompt": t["prompt"],
                       "next": fmt_time(t["next_run"], cfg.tz)} for t in store.tasks(conv_id)],
            "topics": [{"name": t["name"], "messages": t["messages"], "summary": t["summary"]}
                       for t in store.topics(conv_id)],
            "messages": [{"who": m["sender"] or m["role"], "role": m["role"], "topic": m["topic"],
                          "text": m["text"], "time": fmt_time(m["ts"], cfg.tz)[5:16]}
                         for m in store.messages(conv_id, 60)],
        }

    # --- changing ------------------------------------------------------------
    def act(self, action: str, body: dict) -> dict:
        store, cfg, wa = self.store, self.cfg, self.channels.get("whatsapp")
        if action == "settings":
            changes = dict(body.get("changes") or {})
            for key in SECRETS:
                if changes.get(key) == "":
                    changes.pop(key)  # blank means "keep the saved one"
            save_settings(cfg, changes)
            log.info("settings changed: %s", ", ".join(sorted(changes)) or "nothing")
            if "whatsapp.enabled" in changes and wa is not None:
                wa.restart()  # leave or re-enter its connection loop now
        elif action == "chat":
            chat_id, mode = str(body.get("chat_id", "")), body.get("mode")
            if not chat_id or mode not in ("off", "trigger", "always"):
                raise ValueError("chat_id and a mode of off, trigger or always are required")
            if mode == "off":
                store.disable_chat(chat_id)
            else:
                store.enable_chat(chat_id, mode, str(body.get("name", ""))[:80])
            log.info("chat %s set to %s", chat_id, mode)
        elif action.startswith("mail-"):
            mail = self.mail
            if mail is None:
                raise ValueError("email is not running")
            book = mail.book
            if action == "mail-account-save":
                return {"account": {k: v for k, v in book.save_account(body).items() if k != "password"}}
            if action == "mail-account-delete":
                book.delete_account(str(body.get("id", "")))
            elif action == "mail-account-test":
                account = book.account(str(body.get("id", "")))
                if account is None:
                    raise ValueError("save the mailbox first")
                return {"message": mail.test(account)}
            elif action == "mail-rule-save":
                chat_id = str(body.get("chat", ""))
                if chat_id:
                    chat = store.chat(chat_id)
                    if chat is None or not chat["enabled"]:
                        raise ValueError("switch that chat on first")
                return {"rule": book.save_rule(body)}
            elif action == "mail-rule-move":
                book.move_rule(str(body.get("id", "")), int(body.get("step", 0)))
            elif action == "mail-rule-delete":
                book.delete_rule(str(body.get("id", "")))
            elif action == "mail-digest-now":
                rule = book.rule(str(body.get("id", "")))
                if rule is None:
                    raise ValueError("no such rule")
                if not store.queued_mail(rule["id"]):
                    return {"message": "Nothing is waiting for this rule yet."}
                posted = mail.deliver(force_rule=rule["id"])
                return {"message": "Posted." if posted else "Its chat is not reachable right now."}
            else:
                raise ValueError(f"unknown action {action}")
        elif action == "model-test":
            reply, used = backends.complete(cfg, backends.Request(
                system="Answer in one short sentence.", prompt="Say hello and name the model you are.",
                conv_id=0, actor="test", tools=False))
            if self.health is not None:
                self.health.check()   # refresh what the page shows about every backend
            problem = backends.model_problems.get(used)
            note = f" (the model “{problem['model']}” set here did not work; this is the default model)" if problem else ""
            return {"message": f"{used}: {reply[:300]}{note}"}
        elif action == "pair":
            if wa is None:
                raise ValueError("WhatsApp is not running")
            return {"code": wa.request_pair_code(str(body.get("phone", "")))}
        elif action == "unlink":
            if wa is None:
                raise ValueError("WhatsApp is not running")
            wa.unlink()
        elif action in ("wechat-login", "wechat-code", "wechat-unlink"):
            wechat = self.channels.get("wechat")
            if wechat is None:
                raise ValueError("WeChat is not running")
            if action == "wechat-login":
                wechat.start_login()
            elif action == "wechat-code":
                wechat.submit_code(str(body.get("code", "")))
            else:
                wechat.unlink()
        elif action == "instance-add":
            made = instances.add(str(body.get("name", "")), cfg.web.listen)
            # The link carries the new agent's own token. It is handed out once, here;
            # afterwards it is only available on the machine (`tinyagent -i <name> web`).
            host = str(body.get("_host") or "127.0.0.1").rsplit(":", 1)[0]
            new_token = token(load_config(instances.home_of(made["name"])))
            return {"name": made["name"], "service": made["service"],
                    "url": f"http://{host}:{made['port']}/?token={new_token}"}
        elif action == "instance-open":
            # The first agent is the machine's admin page: whoever holds its link can already
            # start and stop the others, so it may also let them in. The others cannot.
            if instances.name_of(cfg.home) != instances.MAIN:
                raise ValueError("only the main agent's page can open the others")
            name = instances.clean_name(str(body.get("name", "")))
            home = instances.home_of(name)
            if not (home / "config.toml").exists():
                raise ValueError("no such agent")
            if not instances.is_running(home):
                raise ValueError("that agent is not running")
            other = load_config(home)
            host = str(body.get("_host") or "127.0.0.1").rsplit(":", 1)[0]
            log.info("opening the page of agent %s from the main page", name)
            return {"url": f"http://{host}:{other.web.port}/?token={token(other)}"}
        elif action == "instance-remove":
            name = str(body.get("name", ""))
            if instances.home_of(instances.clean_name(name)) == cfg.home:
                raise ValueError("this is the agent you are looking at")
            instances.remove(name)
        elif action == "chat-docs":
            chat = store.chat(str(body.get("chat_id", "")))
            if chat is None or not chat["enabled"]:
                raise ValueError("switch the agent on in that chat first")
            store.set_chat_docs(chat["chat_id"], bool(body.get("on")))
            log.info("document library %s in %s", "opened" if body.get("on") else "closed", chat["chat_id"])
        elif action == "brief-now":
            if self.app is None:
                raise ValueError("the agent is not running")
            brief.send(self.app, force=True)
        elif action == "doc-delete":
            Library(self.cfg, store).delete(int(body["id"]))
        elif action == "item-save":
            title = str(body.get("title", "")).strip()[:200]
            if not title:
                raise ValueError("give it a title")
            due, who = clean_due(str(body.get("due", ""))), str(body.get("who", "")).strip()[:60]
            if body.get("id"):
                store.update_item(int(body["id"]), title=title, due=due, who=who)
            else:
                store.add_item(title, due, who, "settings page")
        elif action == "item-done":
            store.update_item(int(body["id"]), done=time.time() if body.get("done") else None)
        elif action == "item-delete":
            store.delete_item(int(body["id"]))
        elif action == "memory-delete":
            store.delete_memory(int(body["session"]), int(body["id"]))
        elif action == "task-delete":
            store.delete_task(int(body["session"]), int(body["id"]))
        elif action == "forget-chat":
            # Drop someone who wrote to the bot from the list of chats on offer.
            store.kv_delete(f"seen:{body.get('chat_id', '')}")
        else:
            raise ValueError(f"unknown action {action}")
        return {}


class _Quiet:
    """Stands in for App where only cfg and store are needed."""

    def __init__(self, cfg, store):
        self.cfg, self.store = cfg, store


def make_handler(hub: Hub, tok: str):
    page = files("tinyagent").joinpath("ui.html").read_bytes()
    # Browsers share cookies between ports of one host, so each agent on a machine
    # needs its own cookie name or opening one page would sign the other out.
    cookie = f"{COOKIE}_{hub.cfg.web.port}"
    name = instances.name_of(hub.cfg.home)
    command = "tinyagent web" if name == instances.MAIN else f"tinyagent -i {name} web"

    class Handler(BaseHTTPRequestHandler):
        server_version = "tinyagent"

        def log_message(self, fmt, *args):  # keep the journal for the agent itself
            log.debug("%s %s", self.address_string(), fmt % args)

        def _send(self, code: int, body: bytes, kind: str, headers: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, data: dict) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _authed(self) -> bool:
            for part in self.headers.get("Cookie", "").split(";"):
                name, _, value = part.strip().partition("=")
                if name in (cookie, COOKIE) and hmac.compare_digest(value, tok):
                    return True
            return False

        def do_GET(self):
            url = urlparse(self.path)
            given = parse_qs(url.query).get("token", [""])[0]
            if url.path == "/" and given:
                if hmac.compare_digest(given, tok):
                    # Trade the token in the address for a cookie and drop it from the URL.
                    self._send(303, b"", "text/plain", {
                        "Location": "/",
                        "Set-Cookie": f"{cookie}={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000"})
                else:
                    self._send(403, b"Wrong token. Run `tinyagent web` for the current address.\n", "text/plain")
                return
            if not self._authed():
                if url.path == "/":
                    self._send(401, SIGN_IN.replace("{command}", command).encode(), "text/html; charset=utf-8")
                else:
                    self._send(401, b"This page needs its access link. Run `tinyagent web` on the machine "
                                    b"where tinyagent is installed and open the address it prints.\n",
                               "text/plain; charset=utf-8")
                return
            try:
                if url.path == "/":
                    self._send(200, page, "text/html; charset=utf-8")
                elif url.path == "/api/state":
                    self._json(200, hub.state())
                elif url.path == "/api/doc-file":
                    query = parse_qs(url.query)
                    data, kind, name = hub.doc_file(int(query.get("id", ["0"])[0]), int(query.get("n", ["1"])[0]))
                    shown = "inline" if kind != "application/octet-stream" else "attachment"
                    self._send(200, data, kind, {
                        "Content-Disposition": f"{shown}; filename*=UTF-8''{quote(name)}"})
                elif url.path == "/api/session":
                    self._json(200, hub.session(int(parse_qs(url.query).get("id", ["0"])[0])))
                else:
                    self._send(404, b"not found\n", "text/plain")
            except Exception as exc:
                log.warning("GET %s: %s", url.path, exc)
                self._json(400, {"error": str(exc)})

        def do_POST(self):
            url = urlparse(self.path)
            # A cookie alone is not enough for changes: the request must come from
            # our own page (custom header, same origin), not a form on another site.
            origin = self.headers.get("Origin", "")
            if (not self._authed() or self.headers.get("X-Tinyagent") != "1"
                    or (origin and urlparse(origin).netloc != self.headers.get("Host", ""))):
                self._json(403, {"error": "not allowed"})
                return
            if not url.path.startswith("/api/"):
                self._json(404, {"error": "not found"})
                return
            try:
                if url.path == "/api/doc-upload":
                    # The one request that is not JSON: the file is the body, its name and
                    # the note ride in headers (percent-encoded, headers being ASCII).
                    size = int(self.headers.get("Content-Length") or 0)
                    if size > MAX_BYTES:
                        self.close_connection = True   # the body is not read
                        raise ValueError(f"file is larger than {MAX_BYTES // 1024 // 1024} MB")
                    head = lambda key: unquote(self.headers.get(key, ""))
                    self._json(200, {"ok": True, **hub.upload(self.rfile.read(size), head("X-Name") or "file",
                                                              head("X-Note"), head("X-Chat"))})
                    return
                length = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
                body = json.loads(self.rfile.read(length) or b"{}")
                body["_host"] = self.headers.get("Host", "")
                self._json(200, {"ok": True, **hub.act(url.path[5:], body)})
            except (ValueError, KeyError, backends.BackendError, RuntimeError, OSError) as exc:
                self._json(400, {"error": str(exc) or exc.__class__.__name__})
            except Exception as exc:
                log.exception("POST %s failed", url.path)
                self._json(500, {"error": str(exc) or exc.__class__.__name__})

    return Handler


def serve(hub: Hub) -> list[ThreadingHTTPServer]:
    """Start the UI on every configured address; returns the servers (already running)."""
    cfg = hub.cfg
    handler = make_handler(hub, token(cfg))
    servers = []
    for host in addresses(cfg):
        try:
            server = ThreadingHTTPServer((host, cfg.web.port), handler)
        except OSError as exc:
            log.warning("web UI cannot listen on %s:%s (%s)", host, cfg.web.port, exc)
            continue
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, name=f"web-{host}", daemon=True).start()
        servers.append(server)
        log.info("web UI on http://%s:%s — `tinyagent web` prints the access link", host, cfg.web.port)
    return servers
