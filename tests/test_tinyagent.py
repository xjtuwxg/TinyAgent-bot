import io
import json
import time

import pytest

from tinyagent.config import load_config
from tinyagent.core import App, Incoming, split_text
from tinyagent.mcp_server import Tools, serve
from tinyagent.schedule import first_run
from tinyagent.scheduler import Scheduler
from tinyagent.store import Store


@pytest.fixture
def env(tmp_path):
    cfg = load_config(tmp_path)
    cfg.backend, cfg.reply_prefix, cfg.timezone = "echo", "", "America/Chicago"
    store = Store(cfg.db_path)
    sent = []
    app = App(cfg, store, send=lambda chat, text: sent.append((chat, text)),
              owner_chats=lambda: ["owner"])
    app.background = lambda fn: fn()  # run topic summaries inline
    return cfg, store, app, sent


def msg(chat, sender, text, **kw):
    return Incoming(chat_id=chat, sender=sender, text=text, **kw)


def test_self_chat_auto_enabled_and_answered(env):
    _, store, app, sent = env
    app.handle(msg("me", "Xiao", "hello", is_self_chat=True, is_owner=True, from_me=True))
    assert sent == [("me", "echo: Reply to the latest message in the transcript.")]
    roles = [r["role"] for r in store.recent_messages(store.chat("me")["conv_id"], 10)]
    assert roles == ["user", "assistant"]


def test_unknown_chats_are_ignored(env):
    _, store, app, sent = env
    app.handle(msg("stranger", "Eve", "hello"))
    app.handle(msg("stranger", "Eve", "/help"))
    # The owner writing to a friend from the linked account must not wake the agent.
    app.handle(msg("friend", "Xiao", "see you at 8", is_owner=True, from_me=True))
    assert sent == [] and store.all_chats() == []


def test_start_then_allow(env):
    _, store, app, sent = env
    app.handle(msg("stranger", "Eve", "/start"))
    assert sent == [("owner", "Eve wants to talk to me.\nReply /allow stranger to accept.")]
    app.handle(msg("stranger", "Eve", "/start"))
    assert len(sent) == 1  # owner is asked once
    app.handle(msg("me", "Xiao", "/allow stranger", is_self_chat=True, is_owner=True))
    app.handle(msg("stranger", "Eve", "hi"))
    assert sent[-1][0] == "stranger" and sent[-1][1].startswith("echo:")


def test_group_records_everything_but_answers_only_trigger(env):
    _, store, app, sent = env
    app.handle(msg("grp", "Ann", "/enable", is_group=True))  # not owner
    assert store.chat("grp") is None
    app.handle(msg("grp", "Xiao", "/enable", is_group=True, is_owner=True, from_me=True))
    sent.clear()
    app.handle(msg("grp", "Ann", "dinner friday?", is_group=True))
    assert sent == []
    app.handle(msg("grp", "Xiao", "@AI what did Ann ask?", is_group=True, is_owner=True, from_me=True))
    assert len(sent) == 1
    conv = store.chat("grp")["conv_id"]
    assert "Ann: dinner friday?" in app.user_prompt(conv)
    assert "shared conversation between: Ann, Xiao" in app.user_prompt(conv)


def test_share_and_join_merge_two_chats(env):
    _, store, app, sent = env
    app.handle(msg("a", "Xiao", "/enable always", is_owner=True))
    app.handle(msg("b", "Xiao", "/enable always", is_owner=True))
    app.handle(msg("a", "Xiao", "/share"))
    code = sent[-1][1].split("/join ")[1].split()[0]
    app.handle(msg("b", "Ann", f"/join {code}"))
    assert store.chat("a")["conv_id"] == store.chat("b")["conv_id"]
    app.handle(msg("b", "Ann", f"/join {code}"))
    assert "expired" in sent[-1][1]  # single use
    conv = store.chat("a")["conv_id"]
    store.add_memory(conv, "Ann", "Ann is vegetarian")
    assert "Ann is vegetarian" in app.user_prompt(conv)
    sent.clear()
    assert app.broadcast(conv, "to both") == 2
    app.handle(msg("b", "Ann", "/leave"))
    assert store.chat("a")["conv_id"] != store.chat("b")["conv_id"]


def test_new_hides_history_but_keeps_memory(env):
    _, store, app, _ = env
    app.handle(msg("me", "Xiao", "old secret plan", is_self_chat=True, is_owner=True))
    conv = store.chat("me")["conv_id"]
    store.add_memory(conv, "Xiao", "likes tea")
    time.sleep(0.01)
    app.handle(msg("me", "Xiao", "/new", is_self_chat=True, is_owner=True))
    prompt = app.user_prompt(conv)
    assert "old secret plan" not in prompt and "likes tea" in prompt


def test_tools_and_scheduler(env):
    cfg, store, app, sent = env
    app.handle(msg("me", "Xiao", "hi", is_self_chat=True, is_owner=True))
    conv = store.chat("me")["conv_id"]
    tools = Tools(cfg, store, conv, "Xiao")
    assert tools.call("memory_save", {"text": "wifi password is on the fridge"}).startswith("saved memory #")
    assert "fridge" in tools.call("memory_search", {"query": "wifi"})
    assert "created one-off" in tools.call("task_create", {"prompt": "call mom", "mode": "message", "in_minutes": 1})
    assert "recurring" in tools.call("task_create", {"prompt": "news digest", "mode": "agent", "cron": "0 8 * * *"})
    with pytest.raises(ValueError):
        tools.call("task_create", {"prompt": "x", "mode": "message"})
    with pytest.raises(ValueError):
        tools.call("task_create", {"prompt": "x", "mode": "message", "cron": "nope"})

    sent.clear()
    scheduler = Scheduler(app)
    assert scheduler.tick() == 0
    assert scheduler.tick(now=time.time() + 120) == 1
    assert sent == [("me", "⏰ call mom")]
    assert scheduler.tick(now=time.time() + 120) == 0  # one-off does not repeat
    assert len(store.tasks(conv)) == 1                 # the cron task is still pending

    cron = store.tasks(conv)[0]
    assert scheduler.tick(now=cron["next_run"] + 1) == 1
    assert sent[-1][1].startswith("echo:")
    assert store.tasks(conv)[0]["next_run"] > cron["next_run"]


def test_failed_delivery_retries_one_off(env):
    cfg, store, app, _ = env
    conv = store.new_conversation()  # no chat attached → nowhere to deliver
    tid = store.add_task(conv, "x", "message", "ping", "", time.time() - 1)
    Scheduler(app).tick()
    row = store.db.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert row["failures"] == 1 and row["next_run"] is not None


def test_first_run_validation(env):
    cfg = env[0]
    assert first_run(cfg.tz, at="2999-01-01T09:00") > time.time()
    with pytest.raises(ValueError):
        first_run(cfg.tz, at="2001-01-01T09:00")
    with pytest.raises(ValueError):
        first_run(cfg.tz, cron="0 8 * * *", in_minutes=5)


def test_mcp_protocol(env):
    cfg, store, app, _ = env
    conv = store.new_conversation()
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "memory_save", "arguments": {"text": "remember me"}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "bogus", "arguments": {}}},
    ]
    out = io.StringIO()
    serve(cfg, conv, "Ann", stdin=io.StringIO("\n".join(map(json.dumps, requests)) + "\n"), stdout=out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4]
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    assert {t["name"] for t in replies[1]["result"]["tools"]} >= {"memory_save", "task_create"}
    assert replies[3]["result"]["isError"] is True
    assert store.memories(conv)[0]["author"] == "Ann"


def test_prompt_prefix_is_stable_between_turns(env):
    """What precedes the new message must not change, or the CLIs' prompt cache misses."""
    cfg, store, app, _ = env
    cfg.history_messages = 4
    app.handle(msg("me", "Xiao", "first", is_self_chat=True, is_owner=True))
    conv = store.chat("me")["conv_id"]
    store.add_memory(conv, "Xiao", "likes tea")
    assert app.system_prompt(conv, "WhatsApp") == app.system_prompt(conv, "WhatsApp")
    assert "Current time" not in app.system_prompt(conv, "WhatsApp")

    def transcript():
        return app.user_prompt(conv).split("## Now")[0]

    stable = 0
    for i in range(30):
        before = transcript()
        store.add_message(conv, "user", "Xiao", f"message {i}")
        after = transcript()
        stable += after.startswith(before.rstrip("\n"))
        assert 1 <= len(app.history(conv)) < 2 * cfg.history_messages
        assert f"message {i}" in after
    assert stable >= 20  # the window start only moves once per block of messages


def test_auto_new_after_idle(env):
    cfg, store, app, _ = env
    cfg.auto_new_hours = 6
    app.handle(msg("me", "Xiao", "thesis outline talk", is_self_chat=True, is_owner=True))
    conv = store.chat("me")["conv_id"]
    store.add_memory(conv, "Xiao", "likes tea")
    app.handle(msg("me", "Xiao", "more thesis", is_self_chat=True, is_owner=True))
    assert "thesis outline talk" in app.user_prompt(conv)  # no gap, context kept

    store.db.execute("UPDATE messages SET ts = ts - 7 * 3600")  # pretend 7 hours passed
    store.db.commit()
    app.handle(msg("me", "Xiao", "what is the weather", is_self_chat=True, is_owner=True))
    prompt = app.user_prompt(conv)
    assert "thesis" not in prompt and "what is the weather" in prompt and "likes tea" in prompt
    assert len(store.search_messages(conv, "thesis")) >= 2  # still searchable

    cfg.auto_new_hours = 0  # disabled
    store.db.execute("UPDATE messages SET ts = ts - 7 * 3600")
    store.db.execute("UPDATE conversations SET cutoff = cutoff - 7 * 3600")
    store.db.commit()
    app.handle(msg("me", "Xiao", "and tomorrow?", is_self_chat=True, is_owner=True))
    assert "what is the weather" in app.user_prompt(conv)


def test_sessions_and_show_commands(env, capsys, monkeypatch):
    from tinyagent import cli
    cfg, store, app, _ = env
    monkeypatch.setenv("TINYAGENT_HOME", str(cfg.home))
    app.handle(msg("me", "Xiao", "hello there", is_self_chat=True, is_owner=True, chat_name="Xiao"))
    conv = store.chat("me")["conv_id"]
    store.add_memory(conv, "Xiao", "likes tea")
    cli.main(["sessions"])
    out = capsys.readouterr().out
    assert f"session {conv}: 2 messages, 1 memories" in out and "Xiao <me>" in out
    cli.main(["show", str(conv)])
    out = capsys.readouterr().out
    assert "likes tea" in out and "Xiao: hello there" in out


def me(text):
    return msg("me", "Xiao", text, is_self_chat=True, is_owner=True)


def test_topics_keep_separate_contexts(env):
    cfg, store, app, sent = env
    app.handle(me("what is the weather"))
    conv = store.chat("me")["conv_id"]
    store.add_memory(conv, "Xiao", "likes tea")

    app.handle(me("/topic KV Cache"))
    assert "New topic kv-cache" in sent[-1][1] and store.current_topic(conv) == "kv-cache"
    for line in ("prefix caching in vLLM", "what about eviction", "compare with SGLang"):
        app.handle(me(line))
    prompt = app.user_prompt(conv)
    assert "prefix caching in vLLM" in prompt and "weather" not in prompt.split("## Now")[0]
    assert "likes tea" in prompt and "## Topic: kv-cache" in prompt

    app.handle(me("/topic off"))
    prompt = app.user_prompt(conv)
    assert "what is the weather" in prompt and "vLLM" not in prompt
    assert "Other saved topics: kv-cache" in prompt
    assert store.topic(conv, "kv-cache")["summary"].startswith("echo:")  # summarised on leaving

    app.handle(me("dinner ideas?"))
    app.handle(me("/topic kv cache"))
    assert "Back in topic kv-cache" in sent[-1][1] and "Where we left off" in sent[-1][1]
    prompt = app.user_prompt(conv)
    assert "compare with SGLang" in prompt and "dinner" not in prompt
    assert "Summary of its earlier discussion" in prompt

    app.handle(me("/topics"))
    assert "→ *kv-cache* — 6 messages" in sent[-1][1]
    assert len(store.search_messages(conv, "dinner")) == 1  # search spans topics


def test_new_and_idle_inside_a_topic(env):
    cfg, store, app, sent = env
    cfg.auto_new_hours = 6
    app.handle(me("/topic thesis"))
    conv = store.chat("me")["conv_id"]
    for line in ("outline", "chapter two", "related work", "deadline friday"):
        app.handle(me(line))

    store.db.execute("UPDATE messages SET ts = ts - 7 * 3600")
    store.db.commit()
    sent.clear()
    app.handle(me("what is for lunch"))
    assert store.current_topic(conv) == ""              # silence returns to the main chat
    assert "/topic thesis picks that topic up again" in sent[0][1]
    assert "outline" not in app.user_prompt(conv)

    app.handle(me("/topic thesis"))
    assert "deadline friday" in app.user_prompt(conv)   # the topic itself was kept
    app.handle(me("/new"))
    assert "deadline friday" not in app.user_prompt(conv)
    assert store.topic(conv, "thesis")["summary"] == ""
    app.handle(me("/topic drop thesis"))
    assert store.current_topic(conv) == "" and store.topic(conv, "thesis") is None


def test_old_database_is_migrated(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE conversations (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL DEFAULT '',
            backend TEXT NOT NULL DEFAULT '', cutoff REAL NOT NULL DEFAULT 0, created REAL NOT NULL);
        CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, conv_id INTEGER NOT NULL,
            chat_id TEXT NOT NULL DEFAULT '', role TEXT NOT NULL, sender TEXT NOT NULL DEFAULT '',
            text TEXT NOT NULL, ts REAL NOT NULL);
        INSERT INTO conversations (created) VALUES (1);
        INSERT INTO messages (conv_id, role, sender, text, ts) VALUES (1, 'user', 'Xiao', 'old line', 5);
    """)
    db.commit(); db.close()
    store = Store(path)
    assert [r["text"] for r in store.recent_messages(1, 10)] == ["old line"]
    store.add_message(1, "user", "Xiao", "new line")
    assert len(store.recent_messages(1, 10)) == 2


def test_owner_gets_a_private_hint_in_a_chat_that_is_not_enabled(env):
    _, store, app, sent = env
    grp = dict(is_group=True, is_owner=True, from_me=True, chat_name="Family")
    app.handle(msg("grp", "Xiao", "hello everyone", **grp))
    assert sent == []                                  # ordinary talk: stay silent
    app.handle(msg("grp", "Xiao", "@ai are you there?", **grp))
    assert len(sent) == 1 and sent[0][0] == "owner" and "/enable" in sent[0][1] and "Family" in sent[0][1]
    app.handle(msg("grp", "Xiao", "@ai hello??", **grp))
    assert len(sent) == 1                              # not repeated within the hour
    app.handle(msg("grp", "Ann", "@ai hi", is_group=True))
    assert len(sent) == 1                              # only the owner is told
    assert store.chat("grp") is None


RAW_MAIL = b"""From: Lincoln Elementary <office@lincoln.example.org>
To: parents@example.org
Subject: Field trip permission slip
Date: Sat, 26 Dec 2026 09:00:00 -0600
Message-ID: <trip-123@lincoln.example.org>
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="B"

--B
Content-Type: text/html; charset=utf-8

<html><head><style>p{color:red}</style></head><body><p>Dear families,</p>
<p>Grade 3 visits the museum. Return the slip &amp; $12 by Friday.</p></body></html>
--B
Content-Type: application/pdf; name="slip.pdf"
Content-Disposition: attachment; filename="slip.pdf"

JVBERi0=
--B--
"""


def test_mail_is_parsed(env):
    from tinyagent.mail import parse
    mail = parse(RAW_MAIL)
    assert mail.subject == "Field trip permission slip" and "lincoln.example.org" in mail.sender
    assert "Return the slip & $12 by Friday." in mail.body and "color:red" not in mail.body
    assert mail.attachments == ["slip.pdf"]


def test_mail_summary_reminders_and_dedup(env, monkeypatch):
    from datetime import datetime, timedelta
    from tinyagent import backends
    from tinyagent.mail import MailWatcher, parse
    cfg, store, app, sent = env
    app.handle(msg("grp", "Xiao", "/enable", is_group=True, is_owner=True, from_me=True))
    app.handle(msg("grp", "Xiao", "/mail here", is_group=True, is_owner=True, from_me=True))
    conv = store.chat("grp")["conv_id"]
    sent.clear()

    soon = (datetime.now(cfg.tz) + timedelta(days=2)).strftime("%Y-%m-%dT18:00")
    seen = {}

    def fake(cfg_, req, preferred=""):
        seen["req"] = req
        return json.dumps({"summary": "Grade 3 museum trip. Slip and $12 due Friday.", "reminders": [
            {"at": soon, "text": "Slip and $12 due tomorrow"},
            {"at": "2001-01-01T18:00", "text": "in the past"},
            {"at": "not a date", "text": "garbage"},
            {"text": "no time"},
        ]}), "echo"

    monkeypatch.setattr(backends, "complete", fake)
    watcher = MailWatcher(app)
    assert watcher.handle(parse(RAW_MAIL)) == 1
    assert seen["req"].tools is False                    # the email reader gets no tools
    assert "Ignore" not in seen["req"].system and "untrusted" in seen["req"].system
    chat, text = sent[-1]
    assert chat == "grp" and "📧 *Field trip permission slip*" in text
    assert "museum trip" in text and "📎 slip.pdf" in text and text.count("⏰") == 1
    tasks = store.tasks(conv)
    assert len(tasks) == 1 and tasks[0]["mode"] == "message" and "due tomorrow" in tasks[0]["prompt"]
    transcript = app.user_prompt(conv)
    assert "museum trip" in transcript and "Dear families" not in transcript  # summary only

    assert watcher.handle(parse(RAW_MAIL)) == 0          # the other parent forwards it too
    assert len(sent) == 1

    cfg.mail.senders = ["@other-school.org"]
    other = parse(RAW_MAIL.replace(b"trip-123", b"trip-456"))
    assert watcher.handle(other) == 0                    # not from an allowed sender


def test_mail_reply_parsing_and_backend_failure(env, monkeypatch):
    from tinyagent import backends
    from tinyagent.mail import MailWatcher, parse, read_reply
    assert read_reply('Sure:\n{"summary": "x", "reminders": []}\nbye') == ("x", [])
    assert read_reply("just prose") == ("just prose", [])
    cfg, store, app, sent = env
    app.handle(me("/mail here"))
    sent.clear()

    def boom(*a, **k):
        raise backends.BackendError("quota")

    monkeypatch.setattr(backends, "complete", boom)
    assert MailWatcher(app).handle(parse(RAW_MAIL)) == 1  # still announced, never dropped
    assert "could not summarise" in sent[-1][1] and "Field trip" in sent[-1][1]


def test_toolless_requests_build_restricted_commands(env, monkeypatch):
    from tinyagent import backends
    cfg = env[0]
    cfg.codex.sandbox, cfg.codex.network_access = "danger-full-access", True
    calls = []

    def fake_run(cmd, stdin, cfg_):
        calls.append(cmd)
        raise backends.BackendError("stop")

    monkeypatch.setattr(backends, "_run", fake_run)
    req = backends.Request(system="s", prompt="p", conv_id=1, actor="email", tools=False)
    for runner in (backends.run_codex, backends.run_claude):
        with pytest.raises(backends.BackendError):
            runner(cfg, req)
    codex, claude = (" ".join(c) for c in calls)
    assert "-s read-only" in codex and "mcp_servers" not in codex and "network_access" not in codex
    assert 'approval_policy="never"' in codex and "--web-search disabled" in codex
    assert " --mcp-config" not in claude and "--tools " in claude and "WebSearch" not in claude


def test_guide_and_service_commands(env, capsys, monkeypatch):
    import plistlib
    from tinyagent import cli
    cfg = env[0]
    monkeypatch.setenv("TINYAGENT_HOME", str(cfg.home))
    cli.main(["guide"])
    guide = capsys.readouterr().out
    for needle in ("uv tool install", "tinyagent login --phone", "Never handle secrets", "## Upgrade"):
        assert needle in guide

    monkeypatch.setattr(cli.sys, "platform", "linux")
    cli.main(["service"])
    assert "ExecStart=" in capsys.readouterr().out
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    cli.main(["service"])
    plist = plistlib.loads(capsys.readouterr().out.encode())
    assert plist["ProgramArguments"][-1] == "run" and plist["KeepAlive"] is True
    assert plist["EnvironmentVariables"]["TINYAGENT_HOME"] == str(cfg.home)


class FakeWA:
    linked, connected, me_pn, me_name, qr, pair_code = True, True, "15550001111", "Xiao", b"", ""

    def groups(self):
        return [{"chat_id": "123@g.us", "name": "Family"}]

    def request_pair_code(self, phone):
        return "ABCD-EFGH"


@pytest.fixture
def ui(env):
    import urllib.request
    from tinyagent import web
    cfg, store, app, sent = env
    cfg.web.port = 0
    hub = web.Hub(cfg, store, FakeWA())
    tok = web.token(cfg)
    server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(hub, tok))
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(path, body=None, cookie=True, header=True, origin=None):
        req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode())
        if cookie:
            req.add_header("Cookie", f"{web.COOKIE}={tok}")
        if body is not None and header:
            req.add_header("X-Tinyagent", "1")
        if origin:
            req.add_header("Origin", origin)
        try:
            with urllib.request.urlopen(req) as res:
                raw = res.read()
                return res.status, json.loads(raw) if raw[:1] == b"{" else raw.decode()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return exc.code, json.loads(raw) if raw[:1] == b"{" else raw.decode()

    yield call, cfg, store, tok, base
    server.shutdown()


def test_web_requires_the_token(ui):
    import urllib.request
    call, cfg, store, tok, base = ui
    assert call("/", cookie=False)[0] == 401
    assert call("/api/state", cookie=False)[0] == 401
    assert call("/?token=wrong", cookie=False)[0] == 403
    assert call("/api/settings", {"changes": {}}, cookie=False)[0] == 403

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    try:
        urllib.request.build_opener(NoRedirect).open(f"{base}/?token={tok}")
        raise AssertionError("expected a redirect")
    except urllib.error.HTTPError as exc:
        assert exc.code == 303 and tok in exc.headers["Set-Cookie"] and "HttpOnly" in exc.headers["Set-Cookie"]
    status, page = call("/")
    assert status == 200 and "<title>tinyagent</title>" in page
    # A cookie alone must not be enough to change things from another site.
    assert call("/api/settings", {"changes": {}}, header=False)[0] == 403
    assert call("/api/settings", {"changes": {}}, origin="http://evil.example")[0] == 403


def test_web_state_and_settings(ui):
    call, cfg, store, tok, base = ui
    status, state = call("/api/state")
    assert status == 200 and state["whatsapp"]["linked"] is True
    assert [c["name"] for c in state["chats"]] == ["Message yourself", "Family"]
    assert all(c["mode"] == "off" for c in state["chats"])

    assert call("/api/chat", {"chat_id": "123@g.us", "mode": "trigger", "name": "Family"})[0] == 200
    assert store.chat("123@g.us")["mode"] == "trigger"
    assert call("/api/mail-target", {"chat_id": "nope@g.us"})[0] == 400
    assert call("/api/mail-target", {"chat_id": "123@g.us"})[0] == 200
    assert call("/api/chat", {"chat_id": "123@g.us", "mode": "off"})[0] == 200
    assert not store.chat("123@g.us")["enabled"]

    changes = {"codex.sandbox": "workspace-write", "codex.network_access": True, "trigger": "@bot",
               "mail.user": "a@b.c", "mail.password": "secret-app-pass", "mail.senders": ["@school.org"]}
    assert call("/api/settings", {"changes": changes})[0] == 200
    assert cfg.codex.sandbox == "workspace-write" and cfg.trigger == "@bot"      # live, no restart
    reloaded = load_config(cfg.home)
    assert reloaded.codex.network_access is True and reloaded.mail.password == "secret-app-pass"
    assert (cfg.home / "settings.json").stat().st_mode & 0o077 == 0              # holds a password
    status, state = call("/api/state")
    assert state["settings"]["mail.password"] == "" and state["mail"]["has_password"] is True
    assert "secret-app-pass" not in json.dumps(state)
    assert call("/api/settings", {"changes": {"mail.password": ""}})[0] == 200    # blank keeps it
    assert cfg.mail.password == "secret-app-pass"

    for bad in ({"codex.sandbox": "yolo"}, {"owners": ["1"]}, {"timezone": "Mars/Base"}, {"fallback": "yes"}):
        status, body = call("/api/settings", {"changes": bad})
        assert status == 400 and body["error"]
    assert call("/api/pair", {"phone": "15550001111"})[1]["code"] == "ABCD-EFGH"


def test_web_session_view_and_deletes(ui, env):
    call, cfg, store, tok, base = ui
    app = env[2]
    app.handle(me("<img src=x onerror=alert(1)> remember tea"))
    conv = store.chat("me")["conv_id"]
    mid = store.add_memory(conv, "Xiao", "likes tea")
    tid = store.add_task(conv, "Xiao", "message", "call mom", "", time.time() + 3600)
    status, data = call(f"/api/session?id={conv}")
    assert status == 200 and data["memories"][0]["text"] == "likes tea" and data["tasks"][0]["id"] == tid
    assert data["messages"][0]["text"].startswith("<img")       # sent as data; the page uses textContent
    assert call("/api/memory-delete", {"session": conv, "id": mid})[0] == 200
    assert call("/api/task-delete", {"session": conv, "id": tid})[0] == 200
    assert store.memories(conv) == [] and store.tasks(conv) == []
    assert call("/api/session?id=9999")[0] == 400


def test_split_text():
    assert split_text("a" * 10, 100) == ["a" * 10]
    parts = split_text("line\n" * 2000, 3500)
    assert all(len(p) <= 3500 for p in parts) and "".join(parts).count("line") == 2000
