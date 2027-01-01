import io
import json
import time
from pathlib import Path

import pytest

from tinyagent.config import load_config
from tinyagent.core import App, Incoming, split_text
from tinyagent.mcp_server import Tools, serve
from tinyagent.schedule import first_run
from tinyagent.scheduler import Scheduler
from tinyagent.store import Store


@pytest.fixture
def env(tmp_path):
    from tinyagent import backends
    backends.model_problems.clear()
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


def test_one_answer_when_two_people_each_have_an_agent(env):
    cfg, store, app, sent = env
    cfg.reply_prefix = "🤖 "
    app.handle(msg("grp", "Xiao", "/enable", is_group=True, is_owner=True, from_me=True))
    sent.clear()
    # Hao has no agent here as far as we know: we answer her.
    app.handle(msg("grp", "Hao", "@ai where to?", is_group=True, sender_id="hao"))
    assert len(sent) == 1
    # Her own agent speaks: recorded, never answered, even though it has the trigger in it.
    app.handle(msg("grp", "Hao", "🤖 You asked @ai about the zoo.", is_group=True, sender_id="hao"))
    assert len(sent) == 1
    assert "Hao's assistant: You asked @ai about the zoo." in app.user_prompt(store.chat("grp")["conv_id"])
    # From now on her calls are her agent's to answer; ours stay ours.
    app.handle(msg("grp", "Hao", "@ai and after that?", is_group=True, sender_id="hao"))
    assert len(sent) == 1
    app.handle(msg("grp", "Ann", "@ai what about me?", is_group=True, sender_id="ann"))
    assert len(sent) == 2
    app.handle(msg("grp", "Xiao", "@ai sum up", is_group=True, is_owner=True, from_me=True, sender_id="me"))
    assert len(sent) == 3
    # Only in the chat where her agent was seen.
    app.handle(msg("grp2", "Xiao", "/enable", is_group=True, is_owner=True, from_me=True))
    sent.clear()
    app.handle(msg("grp2", "Hao", "@ai hello", is_group=True, sender_id="hao"))
    assert len(sent) == 1
    # And not for ever: if her agent goes quiet there, we pick her up again.
    store._run("UPDATE kv SET ts = ts - 40 * 86400 WHERE key = 'agent:grp:hao'")
    sent.clear()
    app.handle(msg("grp", "Hao", "@ai still there?", is_group=True, sender_id="hao"))
    assert len(sent) == 1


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


NEWS_MAIL = b"""From: Riverside Landmark <news@rblandmark.example.com>
Subject: Riverside board approves library budget
Date: Sat, 26 Dec 2026 10:00:00 -0600
Message-ID: <news-%d@rblandmark.example.com>
Content-Type: text/plain; charset=utf-8

The village board voted 5-1 on Monday to approve the library budget.
"""


def mail_setup(env, monkeypatch, reply=None):
    """A watcher with one mailbox and two rules: school mail one by one, news as a digest."""
    from tinyagent import backends
    from tinyagent.mail import MailWatcher
    cfg, store, app, sent = env
    cfg.mail.enabled = True
    app.handle(msg("grp", "Xiao", "/enable", is_group=True, is_owner=True, from_me=True))
    app.handle(me("hi"))
    sent.clear()
    asked = []

    def fake(cfg_, req, preferred=""):
        asked.append(req)
        return (reply(req) if reply else "A briefing."), "echo"

    monkeypatch.setattr(backends, "complete", fake)
    watcher = MailWatcher(app)
    account = watcher.book.save_account({"name": "Family box", "user": "box@example.com", "password": "app-pass"})
    school = watcher.book.save_rule({"name": "School", "account": account["id"], "senders": "lincoln.example.org",
                                     "chat": "grp", "mode": "each", "style": "action"})
    news = watcher.book.save_rule({"name": "Riverside", "subjects": ["riverside"], "chat": "me",
                                   "mode": "digest", "time": "00:00", "style": "news", "language": "Chinese"})
    return watcher, account, school, news, asked


def test_mail_rules_route_by_mailbox_sender_and_subject(env, monkeypatch):
    from tinyagent.mail import MailBook, parse
    watcher, account, school, news, _ = mail_setup(env, monkeypatch)
    book, other = watcher.book, {"id": "zzz"}
    assert book.match(account, parse(RAW_MAIL))["name"] == "School"
    assert book.match(other, parse(RAW_MAIL)) is None                 # School only watches its own mailbox
    assert book.match(other, parse(NEWS_MAIL % 1))["name"] == "Riverside"   # any mailbox, by subject
    assert book.match(account, parse(b"From: shop@example.com\nSubject: Sale!\n\nbuy")) is None
    reloaded = MailBook(env[0], env[1])                               # kept in mail.json, passwords private
    assert [r["name"] for r in reloaded.rules] == ["School", "Riverside"]
    assert (env[0].home / "mail.json").stat().st_mode & 0o077 == 0
    assert "app-pass" not in json.dumps(reloaded.public()) and reloaded.public()["accounts"][0]["has_password"]
    book.save_account({"id": account["id"], "password": ""})          # blank keeps the password
    assert book.account(account["id"])["password"] == "app-pass"
    for bad in ({"mode": "weekly"}, {"style": "poem"}, {"time": "7am"}, {"account": "nope"}):
        with pytest.raises(ValueError):
            book.save_rule({"name": "x", **bad})
    book.delete_account(account["id"])
    assert [r["name"] for r in book.rules] == ["Riverside"]           # its rules go with it


def test_mail_rule_both_either_and_exclusions(env, monkeypatch):
    from tinyagent.mail import Mail
    watcher, account, school, news, _ = mail_setup(env, monkeypatch)
    book = watcher.book
    for rule in list(book.rules):
        book.delete_rule(rule["id"])
    rule = book.save_rule({"name": "R", "senders": ["landmark"], "subjects": ["riverside", "brookfield"]})

    def hit(sender, subject):
        return book.match(account, Mail("<x>", sender, subject, "", "", [])) is not None

    assert rule["match"] == "all"                                  # the default: both boxes must match
    assert hit("news@Landmark.com", "RIVERSIDE budget") and hit("news@landmark.com", "Brookfield zoo")
    assert not hit("news@landmark.com", "Oak Park news") and not hit("other@patch.com", "Riverside budget")

    book.save_rule({"id": rule["id"], "match": "any"})             # either box is enough
    assert hit("news@landmark.com", "Oak Park news") and hit("other@patch.com", "Riverside budget")
    assert not hit("other@patch.com", "Oak Park news")

    book.save_rule({"id": rule["id"], "exclude": "Riverside, CA , sale"})
    assert book.rule(rule["id"])["exclude"] == ["Riverside", "CA", "sale"]   # comma separated, like the others
    book.save_rule({"id": rule["id"], "exclude": ["California", "sale"]})
    assert not hit("news@landmark.com", "Riverside, California wildfire")    # an exclusion always wins
    assert not hit("other@patch.com", "Riverside yard SALE") and hit("other@patch.com", "Riverside budget")

    book.save_rule({"id": rule["id"], "senders": [], "match": "any"})        # one box empty: the other decides
    assert hit("anyone@x.com", "Riverside budget") and not hit("news@landmark.com", "Oak Park news")
    with pytest.raises(ValueError):
        book.save_rule({"id": rule["id"], "match": "sometimes"})
    from tinyagent.mail import MailBook
    stored = json.loads(book.path.read_text())                     # a file written before these options existed
    for old in stored["rules"]:
        old.pop("match"); old.pop("exclude")
    book.path.write_text(json.dumps(stored))
    older = MailBook(env[0], env[1])
    assert older.rules[0]["match"] == "all" and older.rules[0]["exclude"] == []
    assert older.save_rule({"id": rule["id"], "name": "Renamed"})["name"] == "Renamed"   # still editable


def test_mail_each_email_with_reminders(env, monkeypatch):
    from datetime import datetime, timedelta
    from tinyagent.mail import parse
    cfg, store, app, sent = env
    soon = (datetime.now(cfg.tz) + timedelta(days=2)).strftime("%Y-%m-%dT18:00")
    reply = lambda req: json.dumps({"summary": "Grade 3 museum trip. Slip and $12 due Friday.", "reminders": [
        {"at": soon, "text": "Slip and $12 due tomorrow"}, {"at": "2001-01-01T18:00", "text": "in the past"},
        {"at": "not a date", "text": "garbage"}, {"text": "no time"}]})
    watcher, account, school, news, asked = mail_setup(env, monkeypatch, reply)
    assert watcher.enqueue(school, parse(RAW_MAIL)) == 1
    assert watcher.enqueue(school, parse(RAW_MAIL)) == 0              # the other parent forwards it too
    assert watcher.deliver() == 1
    assert asked[0].tools is False and "untrusted" in asked[0].system  # the email reader gets no tools
    chat, text = sent[-1]
    assert chat == "grp" and "📧 *Field trip permission slip*" in text
    assert "museum trip" in text and "📎 slip.pdf" in text and text.count("⏰") == 1
    conv = store.chat("grp")["conv_id"]
    tasks = store.tasks(conv)
    assert len(tasks) == 1 and tasks[0]["mode"] == "message" and "due tomorrow" in tasks[0]["prompt"]
    transcript = app.user_prompt(conv)
    assert "museum trip" in transcript and "Dear families" not in transcript   # summary only
    assert store.queued_mail(school["id"]) == [] and watcher.deliver() == 0


def test_the_list_from_chat_tools(env):
    cfg, store, app, sent = env
    tools = Tools(cfg, store, 1, "Xiao")
    assert tools.call("todo_list", {}) == "the list is empty"
    assert tools.call("todo_add", {"title": "Buy glue"}).startswith("added #1: #1 [ ] Buy glue")
    out = tools.call("todo_add", {"title": "Half day", "due": "2027-01-15", "who": "Caroline"})
    assert "#2 [ ] Fri 2027-01-15 Half day — Caroline" in out
    assert tools.call("todo_add", {"title": "half day", "due": "2027-01-15"}) == "already on the list as #2"
    tools.call("todo_add", {"title": "Dentist", "due": "2027-01-12T09:30"})
    with pytest.raises(ValueError):
        tools.call("todo_add", {"title": "x", "due": "next friday"})
    # Soonest first, undated last; another conversation's tools see the same list.
    other = Tools(cfg, store, 2, "Hao").call("todo_list", {}).splitlines()
    assert [line.split()[0] for line in other] == ["#3", "#2", "#1"] and "Tue 2027-01-12 09:30 Dentist" in other[0]
    assert "ticked off" in tools.call("todo_done", {"id": 3})
    assert "Dentist" not in tools.call("todo_list", {}) and "[x]" in tools.call("todo_list", {"done": True})
    assert "reopened" in tools.call("todo_done", {"id": 3, "undo": True})
    assert "Sat 2027-01-16 Half day" in tools.call("todo_update", {"id": 2, "due": "2027-01-16"})
    assert "Buy glue sticks" in tools.call("todo_update", {"id": 1, "title": "Buy glue sticks"})
    assert tools.call("todo_delete", {"id": 1}) == "removed entry #1"
    assert tools.call("todo_delete", {"id": 1}) == "no entry #1" and tools.call("todo_done", {"id": 9}) == "no entry #9"


def test_mail_puts_dated_things_on_the_list(env, monkeypatch):
    from datetime import datetime, timedelta
    from tinyagent.mail import parse
    cfg, store, app, sent = env
    day = lambda n: (datetime.now(cfg.tz) + timedelta(days=n)).strftime("%Y-%m-%d")
    reply = lambda req: json.dumps({"summary": "Trip on Friday.", "reminders": [], "items": [
        {"title": "Museum trip", "due": day(3) + "T09:00", "who": "Caroline"},
        {"title": "Slip and $12 due", "due": day(2)},
        {"title": "Already over", "due": day(-1)}, {"title": "No date", "due": ""},
        {"title": "Misread year", "due": day(900)}, {"title": "Garbage", "due": "soon"}, "junk"]})
    watcher, account, school, news, asked = mail_setup(env, monkeypatch, reply)
    watcher.enqueue(school, parse(RAW_MAIL))
    assert watcher.deliver() == 1
    assert [(r["title"], r["who"], r["source"]) for r in store.items()] == \
        [("Slip and $12 due", "", "email"), ("Museum trip", "Caroline", "email")]
    assert sent[-1][1].count("🗓 On the list:") == 2 and "Museum trip — Caroline" in sent[-1][1]
    watcher.enqueue(school, parse(RAW_MAIL.replace(b"trip-123@", b"trip-124@")))
    watcher.deliver()                                                   # the school writes again
    assert len(store.items()) == 2 and "🗓" not in sent[-1][1]


def tiny_pdf(lines):
    """A real one-page PDF saying `lines`, small enough to write by hand."""
    text = "BT /F1 12 Tf 72 720 Td " + " ".join(f"({line}) Tj 0 -16 Td" for line in lines) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        " /Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(text)} >>\nstream\n{text}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = "%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n" + "".join(f"{o:010d} 00000 n \n" for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    return out.encode("latin-1")


def test_document_library(env):
    from tinyagent.docs import CLOSED, receive
    cfg, store, app, sent = env
    pdf = receive(cfg, tiny_pdf(["VisionCare Plus 2027", "Network: EyeNet Choice",
                                 "Frames: 150 dollar allowance every 24 months"]), "Vision ../policy?.pdf", "MSG1")
    assert pdf.startswith(str(cfg.media_dir)) and pdf.endswith("MSG1-policy_.pdf")       # no way out of the folder
    photo = receive(cfg, b"\xff\xd8 not really a jpeg", "card.jpg", "MSG2")
    # The owner's own line has the library open without being asked; a group does not.
    app.handle(msg("me", "Xiao", "keep this", is_self_chat=True, is_owner=True, files=[pdf]))
    app.handle(msg("grp", "Xiao", "/enable", is_group=True, is_owner=True, from_me=True))
    conv = store.chat("me")["conv_id"]
    assert f"[file: {pdf}]" in app.user_prompt(conv)
    assert store.chat("me")["docs"] == 1 and not store.chat("grp")["docs"]
    mine = Tools(cfg, store, conv, "Xiao", "me")
    theirs = Tools(cfg, store, store.chat("grp")["conv_id"], "Ann", "grp")
    for name, args in (("doc_list", {}), ("doc_read", {"ref": "1"}), ("doc_delete", {"id": 1}),
                       ("doc_save", {"files": [pdf], "title": "x", "summary": "y"})):
        with pytest.raises(ValueError, match="not open in this chat"):
            theirs.call(name, args)
    with pytest.raises(ValueError, match="not open"):
        Tools(cfg, store, conv, "Xiao").call("doc_list", {})                               # no chat, no library

    assert "EyeNet Choice" in theirs.call("doc_read", {"ref": pdf})     # a file sent to a chat can be read there
    assert mine.call("doc_list", {}) == "the library is empty"
    assert "EyeNet Choice" in mine.call("doc_read", {"ref": pdf})
    assert "no text could be read" in mine.call("doc_read", {"ref": photo})
    for outside in (str(cfg.db_path), str(cfg.media_dir / ".." / "config.toml"), "/etc/passwd"):
        with pytest.raises(ValueError, match="not a file that was sent"):
            mine.call("doc_read", {"ref": outside})
        with pytest.raises(ValueError, match="not a file that was sent"):
            mine.call("doc_save", {"files": [outside], "title": "x", "summary": "y"})
    with pytest.raises(ValueError, match="no text could be read"):
        mine.call("doc_save", {"files": [photo], "title": "Member card", "summary": "ids"})
    out = mine.call("doc_save", {"files": [pdf], "title": "VisionCare Plus 2027", "kind": "vision",
                                 "summary": "Network EyeNet Choice. Frames $150 / 24 months.", "expires": "2027-12-31"})
    assert out == "kept as #1 [vision] VisionCare Plus 2027 (ends 2027-12-31) — 1 page(s) of text"
    card = mine.call("doc_save", {"files": [photo], "title": "Member card", "summary": "ids",
                                  "text": "Member 12345, group 99"})                       # a photo, read by the model
    assert card.startswith("kept as #2 Member card")
    kept = sorted(p.name for p in cfg.docs_dir.iterdir())
    assert kept == ["1-1-policy_.pdf", "1.txt", "2-1-card.jpg", "2.txt"]
    listing = mine.call("doc_list", {})
    assert "#1 [vision] VisionCare Plus 2027" in listing and "Frames $150 / 24 months." in listing
    assert "page 1 of 1" in mine.call("doc_read", {"ref": "#1"}) and "150 dollar" in mine.call("doc_read", {"ref": 1})
    found = mine.call("doc_read", {"ref": "1", "find": "frames allowance"})
    assert "(page 1)" in found and "every 24 months" in found
    assert "nothing about" in mine.call("doc_read", {"ref": "1", "find": "dental"})
    assert mine.call("doc_read", {"ref": "2"}).endswith("Member 12345, group 99")
    assert "(ends 2028-12-31)" in mine.call("doc_update", {"id": 1, "expires": "2028-12-31"})
    assert mine.call("doc_read", {"ref": "9"}) == "no document #9"

    # The owner opens it in the group; then the people there can ask too.
    app.handle(msg("grp", "Ann", "/docs on", is_group=True))
    assert not store.chat("grp")["docs"]
    app.handle(msg("grp", "Xiao", "/docs on", is_group=True, is_owner=True, from_me=True))
    assert "VisionCare" in theirs.call("doc_list", {})
    app.handle(msg("grp", "Xiao", "/docs off", is_group=True, is_owner=True, from_me=True))
    with pytest.raises(ValueError):
        theirs.call("doc_list", {})

    assert mine.call("doc_delete", {"id": 1}) == "removed document #1"
    assert sorted(p.name for p in cfg.docs_dir.iterdir()) == ["2-1-card.jpg", "2.txt"]
    assert mine.call("doc_delete", {"id": 1}) == "no document #1"


def test_web_documents_page(ui, env):
    import urllib.request
    from tinyagent import web
    from tinyagent.docs import Library, receive
    call, cfg, store, tok, base = ui
    store.enable_chat("123@g.us", "trigger", "Family")
    pdf = receive(cfg, tiny_pdf(["Home policy HO-3", "Dwelling 400000"]), "home.pdf", "M1")
    Library(cfg, store).save([pdf], "Home policy", "home", "Dwelling $400k", "2027-06-30", who="Xiao")
    state = call("/api/state")[1]
    assert state["docs"][0] | {"added": ""} == {"id": 1, "title": "Home policy", "kind": "home", "added": "",
        "summary": "Dwelling $400k", "expires": "2027-06-30", "added_by": "Xiao", "files": ["home.pdf"]}
    family = next(c for c in state["chats"] if c["chat_id"] == "123@g.us")
    assert family["docs"] is False
    assert call("/api/chat-docs", {"chat_id": "123@g.us", "on": True})[0] == 200
    assert next(c for c in call("/api/state")[1]["chats"] if c["chat_id"] == "123@g.us")["docs"] is True
    assert call("/api/chat-docs", {"chat_id": "nobody@g.us", "on": True})[0] == 400     # only where it works

    def fetch(path, cookie=True):
        req = urllib.request.Request(base + path)
        if cookie:
            req.add_header("Cookie", f"{web.COOKIE}={tok}")
        try:
            with urllib.request.urlopen(req) as res:
                return res.status, res.read(), res.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers
    status, body, headers = fetch("/api/doc-file?id=1&n=1")
    assert status == 200 and body.startswith(b"%PDF") and headers["Content-Type"] == "application/pdf"
    assert fetch("/api/doc-file?id=1&n=1", cookie=False)[0] == 401                      # not without signing in
    assert fetch("/api/doc-file?id=1&n=2")[0] == 400 and fetch("/api/doc-file?id=7&n=1")[0] == 400
    assert call("/api/doc-delete", {"id": 1})[0] == 200
    assert call("/api/state")[1]["docs"] == [] and not list(cfg.docs_dir.iterdir())


def test_web_upload_goes_to_the_agent(ui, env, monkeypatch):
    import urllib.request
    from urllib.parse import quote
    from tinyagent import backends, web
    call, cfg, store, tok, base = ui
    _, _, app, sent = env
    asked = []
    monkeypatch.setattr(backends, "complete", lambda cfg, req, preferred="": (asked.append(req), ("Kept it.", "echo"))[1])

    def upload(data, name="vision.pdf", note="2027 年眼科保险", chat="me", header=True, size=None):
        req = urllib.request.Request(base + "/api/doc-upload", data=data, headers={
            "Cookie": f"{web.COOKIE}={tok}", "X-Name": quote(name), "X-Note": quote(note), "X-Chat": quote(chat)})
        if header:
            req.add_header("X-Tinyagent", "1")
        if size:
            req.add_header("Content-Length", str(size))
        try:
            with urllib.request.urlopen(req) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())
    pdf = tiny_pdf(["Vision plan V-1", "Frames 150 every 12 months"])
    assert upload(pdf)[0] == 400                                   # no chat has the library open yet
    app.handle(msg("me", "Xiao", "hello", is_self_chat=True, is_owner=True, from_me=True))
    asked.clear(), sent.clear()
    assert upload(pdf, header=False)[0] == 403                     # only from our own page
    assert upload(b"")[0] == 400 and upload(pdf, chat="nobody")[0] == 400
    assert upload(b"x", size=26 * 1024 * 1024)[0] == 400           # too large, refused before it is read
    status, body = upload(pdf, note="/docs off")
    assert status == 200 and body["chat"] == "Xiao"
    assert sent == [("me", "Kept it.")] and len(asked) == 1        # the agent answered in that chat
    assert store.chat("me")["docs"] == 1                           # the note was not run as a command
    prompt = asked[0].prompt
    path = next(p for p in cfg.media_dir.iterdir() if p.name.endswith("vision.pdf"))
    assert f"[file: {path}]" in prompt and "The owner's note: /docs off" in prompt
    assert "Frames 150" in path.with_name(path.name + ".txt").read_text()
    assert asked[0].chat_id == "me"
    asked.clear()
    assert upload(b"\x89PNG fake", name="card.png", note="")[0] == 200   # a photo goes in as a picture
    assert asked[0].images and asked[0].images[0].endswith("card.png")


def test_mail_daily_digest(env, monkeypatch):
    from tinyagent.mail import parse
    cfg, store, app, sent = env
    watcher, account, school, news, asked = mail_setup(env, monkeypatch, lambda req: "*Library* budget passed 5-1.")
    for i in (1, 2, 3):
        watcher.enqueue(news, parse(NEWS_MAIL % i))
    assert watcher.state()["rules"][1]["queued"] == 3
    assert watcher.deliver() == 1                                     # one post for the lot
    assert len(sent) == 1 and sent[0][0] == "me"
    assert sent[0][1].startswith("📰 *Riverside* — 3 emails") and "budget passed" in sent[0][1]
    assert asked[0].tools is False and "Chinese" in asked[0].system and asked[0].prompt.count("### Email") == 3
    assert store.tasks(store.chat("me")["conv_id"]) == []             # news makes no reminders

    watcher.enqueue(news, parse(NEWS_MAIL % 4))
    assert watcher.deliver() == 0 and len(sent) == 1                  # already sent today: waits for tomorrow
    assert watcher.deliver(force_rule=news["id"]) == 1 and "1 email\n" in sent[-1][1]

    watcher.book.save_rule({"id": news["id"], "time": "23:59"})
    store.kv_delete(f"mail:digest:{news['id']}")
    watcher.enqueue(news, parse(NEWS_MAIL % 5))
    from datetime import datetime
    if datetime.now(cfg.tz).strftime("%H:%M") < "23:59":
        assert watcher.deliver() == 0                                 # not time yet


def test_mail_waits_for_a_chat_and_survives_failures(env, monkeypatch):
    from tinyagent import backends
    from tinyagent.mail import parse, read_reply
    assert read_reply('Sure:\n{"summary": "x", "reminders": []}\nbye') == ("x", [], [])
    assert read_reply("just prose") == ("just prose", [], [])
    cfg, store, app, sent = env
    watcher, account, school, news, _ = mail_setup(env, monkeypatch)
    watcher.book.save_rule({"id": school["id"], "chat": ""})          # no chat chosen yet: mail is kept
    watcher.enqueue(watcher.book.rule(school["id"]), parse(RAW_MAIL))
    assert watcher.deliver() == 0 and len(store.queued_mail(school["id"])) == 1
    watcher.book.save_rule({"id": school["id"], "chat": "grp"})

    def boom(*a, **k):
        raise backends.BackendError("quota")

    monkeypatch.setattr(backends, "complete", boom)
    assert watcher.deliver() == 1                                     # a single email is still announced
    assert "could not summarise" in sent[-1][1] and "Field trip" in sent[-1][1]
    watcher.enqueue(news, parse(NEWS_MAIL % 9))
    with pytest.raises(backends.BackendError):
        watcher.deliver()                                             # a digest is not: it is kept…
    assert len(store.queued_mail(news["id"])) == 1                    # …and tried again next round


def test_mail_old_settings_become_a_mailbox_and_a_rule(env):
    from tinyagent.mail import MailBook
    cfg, store, app, _ = env
    cfg.mail.user, cfg.mail.password, cfg.mail.language, cfg.mail.senders = "old@example.com", "pw", "Chinese", ["@school.org"]
    store.kv_set("mail:chat", "grp")
    book = MailBook(cfg, store)
    assert book.accounts[0]["user"] == "old@example.com" and book.accounts[0]["password"] == "pw"
    rule = book.rules[0]
    assert (rule["chat"], rule["language"], rule["senders"], rule["mode"]) == ("grp", "Chinese", ["@school.org"], "each")
    assert (cfg.home / "mail.json").exists()


def test_web_mail_accounts_and_rules(env, monkeypatch):
    from tinyagent import web
    watcher, account, school, news, _ = mail_setup(env, monkeypatch)
    cfg, store, app, sent = env
    hub = web.Hub(cfg, store, {}, watcher)
    state = hub.state()["mail"]
    assert [a["user"] for a in state["accounts"]] == ["box@example.com"] and "app-pass" not in json.dumps(state)
    assert [(r["name"], r["mode"], r["queued"]) for r in state["rules"]] == [("School", "each", 0), ("Riverside", "digest", 0)]

    made = hub.act("mail-account-save", {"user": "me@gmail.com", "password": "second-pass"})["account"]
    assert "password" not in made and len(watcher.book.accounts) == 2
    with pytest.raises(ValueError):
        hub.act("mail-rule-save", {"name": "x", "chat": "not-enabled@g.us"})    # only into a chat that is on
    rule = hub.act("mail-rule-save", {"name": "Bills", "account": made["id"], "senders": ["@utility.com"],
                                      "chat": "me", "mode": "digest", "time": "08:30"})["rule"]
    assert rule["id"] and watcher.book.rule(rule["id"])["time"] == "08:30"
    assert hub.act("mail-digest-now", {"id": rule["id"]})["message"].startswith("Nothing")
    from tinyagent.mail import parse
    watcher.enqueue(watcher.book.rule(rule["id"]), parse(NEWS_MAIL % 1))
    assert hub.act("mail-digest-now", {"id": rule["id"]})["message"] == "Posted."
    assert sent[-1][0] == "me" and sent[-1][1].startswith("📰 *Bills*")
    hub.act("mail-rule-delete", {"id": rule["id"]})
    hub.act("mail-account-delete", {"id": made["id"]})
    assert len(watcher.book.accounts) == 1 and len(watcher.book.rules) == 2


def test_mail_poll_reads_only_wanted_mail(env, monkeypatch):
    """Mail no rule wants is looked at by its headers only."""
    import imaplib
    watcher, account, school, news, _ = mail_setup(env, monkeypatch)
    mails = {5: RAW_MAIL, 6: b"From: shop@example.com\nSubject: Sale!\nMessage-ID: <s1>\n\nSECRET BODY",
             7: NEWS_MAIL % 7}
    fetched = []

    class Box:
        def __init__(self, *a, **k):
            pass

        def login(self, user, password):
            assert (user, password) == ("box@example.com", "app-pass")

        def status(self, folder, what):
            return "OK", [b'"INBOX" (UIDNEXT %d UIDVALIDITY 1)' % (max(mails) + 1)]

        def select(self, folder, readonly=False):
            assert readonly
            return "OK", [b"3"]

        def uid(self, command, *args):
            if command == "search":
                return "OK", [b" ".join(str(u).encode() for u in mails)]
            uid, what = int(args[0]), args[1]
            fetched.append((uid, "full" if what == "(BODY.PEEK[])" else "head"))
            raw = mails[uid]
            return "OK", [(b"x", raw if "HEADER" not in what else raw.split(b"\n\n")[0] + b"\n\n")]

        def logout(self):
            pass

    monkeypatch.setattr(imaplib, "IMAP4_SSL", Box)
    store = env[1]
    assert watcher.poll(account) == 0                                 # first contact: start from now
    store.kv_set("mail:uid:box@example.com:INBOX:1", "4")
    assert watcher.poll(account) == 2
    assert fetched == [(5, "head"), (5, "full"), (6, "head"), (7, "head"), (7, "full")]
    assert len(store.queued_mail(school["id"])) == 1 and len(store.queued_mail(news["id"])) == 1
    assert "SECRET BODY" not in json.dumps([dict(r) for r in store.queued_mail(school["id"]) + store.queued_mail(news["id"])])
    assert watcher.poll(account) == 0                                 # nothing is handled twice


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
    connected, restarts = True, 0

    def state(self):
        return {"enabled": True, "linked": True, "connected": True, "number": "15550001111",
                "name": "Xiao", "qr": "", "pair_code": ""}

    def known_chats(self):
        return [{"chat_id": "15550001111@s.whatsapp.net", "name": "Message yourself", "kind": "self"},
                {"chat_id": "123@g.us", "name": "Family", "kind": "group"}]

    def request_pair_code(self, phone):
        return "ABCD-EFGH"

    def restart(self):
        FakeWA.restarts += 1


@pytest.fixture
def ui(env):
    import urllib.request
    from tinyagent import web
    cfg, store, app, sent = env
    cfg.web.port = 0
    hub = web.Hub(cfg, store, {"whatsapp": FakeWA()}, app=app)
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


def test_web_listen_addresses(env, monkeypatch):
    from tinyagent import web
    cfg = env[0]
    monkeypatch.setattr(web, "tailscale_ip", lambda: "100.64.0.9")
    for listen, expected in (("127.0.0.1", ["127.0.0.1"]), ("local", ["127.0.0.1"]),
                             ("tailscale", ["127.0.0.1", "100.64.0.9"]), ("0.0.0.0", ["0.0.0.0"]),
                             ("192.168.1.5", ["127.0.0.1", "192.168.1.5"])):
        cfg.web.listen = listen
        assert web.addresses(cfg) == expected
    monkeypatch.setenv("TINYAGENT_WEB_LISTEN", "0.0.0.0")
    assert load_config(cfg.home).web.listen == "0.0.0.0"


def test_web_requires_the_token(ui):
    import urllib.request
    call, cfg, store, tok, base = ui
    status, page = call("/", cookie=False)
    assert status == 401 and "Sign in" in page and "tinyagent web" in page and tok not in page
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
    assert status == 200 and state["channels"]["whatsapp"]["linked"] is True
    assert [c["name"] for c in state["chats"]] == ["Message yourself", "Family"]
    assert all(c["mode"] == "off" for c in state["chats"])

    assert call("/api/chat", {"chat_id": "123@g.us", "mode": "trigger", "name": "Family"})[0] == 200
    assert store.chat("123@g.us")["mode"] == "trigger"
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
    assert state["settings"]["mail.password"] == "" and state["saved"]["mail.password"] is True
    assert "secret-app-pass" not in json.dumps(state)
    assert call("/api/settings", {"changes": {"mail.password": ""}})[0] == 200    # blank keeps it
    assert cfg.mail.password == "secret-app-pass"

    for bad in ({"codex.sandbox": "yolo"}, {"owners": ["1"]}, {"timezone": "Mars/Base"}, {"fallback": "yes"}):
        status, body = call("/api/settings", {"changes": bad})
        assert status == 400 and body["error"]
    assert call("/api/pair", {"phone": "15550001111"})[1]["code"] == "ABCD-EFGH"
    assert call("/api/settings", {"changes": {"whatsapp.enabled": False, "telegram.token": "123:abc"}})[0] == 200
    assert FakeWA.restarts == 1 and cfg.whatsapp.enabled is False
    status, state = call("/api/state")
    assert state["saved"]["telegram.token"] is True and "123:abc" not in json.dumps(state)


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


class FakeTelegramAPI:
    """Just enough of the Bot API: queued updates in, sent messages out."""

    def __init__(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        api = self
        self.updates, self.sent, self.next_id, self.calls = [], [], 1, []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                token, method = self.path.strip("/").split("/")
                api.calls.append(method)
                if token != "bot123:good":
                    out, code = {"ok": False, "description": "Unauthorized"}, 401
                elif method == "getMe":
                    out, code = {"ok": True, "result": {"id": 999, "username": "tiny_test_bot"}}, 200
                elif method == "getUpdates":
                    ready = [u for u in api.updates if u["update_id"] >= body.get("offset", 0)]
                    if not ready:
                        time.sleep(0.05)
                    out, code = {"ok": True, "result": ready}, 200
                else:
                    if method == "sendMessage":
                        api.sent.append((body["chat_id"], body["text"]))
                    out, code = {"ok": True, "result": True}, 200
                raw = json.dumps(out).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def push(self, chat_id, user_id, name, text, kind="private", title=None, **extra):
        message = {"chat": {"id": chat_id, "type": kind, "title": title},
                   "from": {"id": user_id, "first_name": name}, "text": text, **extra}
        self.updates.append({"update_id": self.next_id, "message": message})
        self.next_id += 1


def wait_for(cond, seconds=5):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_telegram_end_to_end(env):
    from tinyagent.channels import Router, seen_chats
    from tinyagent.telegram import Telegram
    cfg, store, _, _ = env
    api = FakeTelegramAPI()
    cfg.telegram.api, cfg.telegram.token, cfg.telegram.enabled = api.url, "123:good", True
    router = Router()
    app = App(cfg, store, send=router.send, typing=router.typing,
              owner_chats=router.owner_chats, connected=router.connected)
    tg = Telegram(cfg, store, app)
    router.add("telegram", tg)
    tg.start()
    try:
        assert wait_for(lambda: tg.connected) and tg.username == "tiny_test_bot"
        code = tg.pair_code()

        api.push(50, 50, "Eve", "hello bot")                       # a stranger: silence, but listed
        assert wait_for(lambda: seen_chats(store, "tg:"))
        assert api.sent == [] and store.chat("tg:50") is None
        assert seen_chats(store, "tg:") == [{"chat_id": "tg:50", "name": "Eve", "kind": "person"}]
        api.push(50, 50, "Eve", "/start WRONG1")                   # a wrong code claims nothing
        api.push(7, 7, "Xiao", "/start")                           # Start pressed without the code
        assert wait_for(lambda: len(api.sent) == 2)
        assert [s[0] for s in api.sent] == [50, 7] and all("settings page" in s[1] for s in api.sent)
        assert cfg.telegram.owners == [] and store.chat("tg:50") is None
        api.sent.clear()
        api.push(7, 7, "Xiao", f"/start {code}")                   # the owner claims the bot
        assert wait_for(lambda: len(api.sent) == 1)
        assert api.sent[0][0] == 7 and "Linked" in api.sent[0][1]
        assert cfg.telegram.owners == ["7"] and store.chat("tg:7")["mode"] == "always"
        assert tg.pair_code() != code                              # single use
        assert load_config(cfg.home).telegram.owners == ["7"]      # survives a restart

        api.push(7, 7, "Xiao", "what is 2+2")
        assert wait_for(lambda: len(api.sent) == 2) and api.sent[1][1].startswith("echo:")
        assert "sendChatAction" in api.calls
        api.push(50, 50, "Eve", "/start")                # once owned: silence for her, a note for the owner
        assert wait_for(lambda: len(api.sent) == 3)
        assert api.sent[2][0] == 7 and "/allow tg:50" in api.sent[2][1]
        api.sent.pop()

        api.push(-100, 7, "Xiao", "/enable@tiny_test_bot", kind="supergroup", title="Family")
        assert wait_for(lambda: len(api.sent) == 3) and store.chat("tg:-100")["mode"] == "trigger"
        api.push(-100, 8, "Ann", "dinner at six?", kind="supergroup", title="Family")
        api.push(-100, 8, "Ann", "/help@some_other_bot", kind="supergroup", title="Family")
        api.push(-100, 8, "Ann", "@Tiny_Test_Bot what did I ask?", kind="supergroup", title="Family")
        assert wait_for(lambda: len(api.sent) == 4)
        assert api.sent[3][0] == -100
        conv = store.chat("tg:-100")["conv_id"]
        assert "Ann: dinner at six?" in app.user_prompt(conv)
        assert "/help" not in app.user_prompt(conv)                # addressed to another bot

        cfg.telegram.token = "bad"                                 # a wrong token is reported, not fatal
        assert wait_for(lambda: tg.error == "Unauthorized") and not tg.connected
        assert app.reachable(conv) == []                           # tasks wait while it is offline
    finally:
        tg.stop()
        api.server.shutdown()


class FakeILink:
    """Tencent's iLink bot service, reduced to what the WeChat channel uses."""

    def __init__(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        api = self
        self.status, self.inbox, self.sent, self.typing, self.token = ["wait", "scaned", "confirmed"], [], [], [], "tok-1"

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, data):
                raw = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                assert self.headers["iLink-App-Id"] == "bot"
                status = api.status.pop(0) if len(api.status) > 1 else api.status[0]
                out = {"status": status}
                if status == "confirmed":
                    out.update(bot_token=api.token, ilink_bot_id="b0f5@im.bot", ilink_user_id="me@im.wechat",
                               baseurl=api.url)
                self.reply(out)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                path = self.path.split("?")[0]
                if path == "/ilink/bot/get_bot_qrcode":
                    return self.reply({"qrcode": "KEY", "qrcode_img_content": "https://liteapp.weixin.qq.com/q/x", "ret": 0})
                if self.headers.get("Authorization") != f"Bearer {api.token}":
                    return self.reply({"errcode": -14, "errmsg": "session timeout"})
                assert body["base_info"]["channel_version"] and self.headers["AuthorizationType"] == "ilink_bot_token"
                if path == "/ilink/bot/getupdates":
                    msgs, api.inbox = api.inbox, []
                    if not msgs:
                        time.sleep(0.05)
                    return self.reply({"ret": 0, "msgs": msgs, "get_updates_buf": f"cur{len(api.sent)}"})
                if path == "/ilink/bot/sendmessage":
                    m = body["msg"]
                    if m["context_token"] == "stale":
                        return self.reply({"ret": -2, "errmsg": "rejected"})
                    api.sent.append((m["to_user_id"], m["context_token"], m["item_list"][0]["text_item"]["text"]))
                    return self.reply({"ret": 0})
                if path == "/ilink/bot/getconfig":
                    return self.reply({"ret": 0, "typing_ticket": "T"})
                if path == "/ilink/bot/sendtyping":
                    api.typing.append(body["status"])
                    return self.reply({"ret": 0})
                self.reply({"ret": -1})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def push(self, user, text, ctx="c1", kind=1):
        item = {"type": 1, "text_item": {"text": text}} if kind == 1 else {"type": 3, "voice_item": {"text": text}}
        self.inbox.append({"message_type": 1, "from_user_id": user, "context_token": ctx, "item_list": [item]})


def test_wechat_end_to_end(env):
    from tinyagent.channels import Router
    from tinyagent.wechat import WeChat
    cfg, store, _, _ = env
    api = FakeILink()
    cfg.wechat.api, cfg.wechat.enabled = api.url, True
    router = Router()
    app = App(cfg, store, send=router.send, typing=router.typing,
              owner_chats=router.owner_chats, connected=router.connected)
    wx = WeChat(cfg, store, app)
    router.add("wechat", wx)
    wx.start()
    try:
        assert wx.state()["linked"] is False and not wx.connected
        wx.start_login()
        assert wait_for(lambda: wx.state()["linked"], 10)
        assert wx.account["owner"] == "me@im.wechat" and wait_for(lambda: wx.connected)
        assert WeChat(cfg, store, app).account["token"] == "tok-1"        # the link survives a restart

        api.push("me@im.wechat", "hello")
        assert wait_for(lambda: len(api.sent) == 1)
        assert api.sent[0][:2] == ("me@im.wechat", "c1") and api.sent[0][2].startswith("echo:")
        assert store.chat("wx:me@im.wechat")["mode"] == "always"          # the owner's chat needs no switch
        assert wait_for(lambda: 2 in api.typing)                          # typing shown, then cancelled
        api.push("me@im.wechat", "transcribed voice note", ctx="c2", kind=3)
        assert wait_for(lambda: len(api.sent) == 2) and api.sent[1][1] == "c2"
        assert "transcribed voice note" in app.user_prompt(store.chat("wx:me@im.wechat")["conv_id"])

        api.push("stranger@im.wechat", "hi")                              # someone else: silence
        time.sleep(0.3)
        assert len(api.sent) == 2 and store.chat("wx:stranger@im.wechat") is None

        # The bot may only answer: ten replies per context, and only for a day.
        conv = store.chat("wx:me@im.wechat")["conv_id"]
        assert app.reachable(conv) == ["wx:me@im.wechat"]
        for _ in range(9):
            wx.send("wx:me@im.wechat", "x")
        assert app.reachable(conv) == []
        with pytest.raises(RuntimeError):
            wx.send("wx:me@im.wechat", "eleventh")
        tid = store.add_task(conv, "Me", "message", "call mom", "", time.time() - 1)
        assert Scheduler(app).tick() == 0                                 # the reminder waits…
        api.push("me@im.wechat", "I'm back", ctx="c3")
        assert wait_for(lambda: app.reachable(conv) == ["wx:me@im.wechat"])
        assert wait_for(lambda: any(s[2].startswith("echo:") and s[1] == "c3" for s in api.sent))
        assert Scheduler(app).tick() == 1 and api.sent[-1][2] == "⏰ call mom"  # …and is delivered then
        assert store.tasks(conv) == [] and tid

        api.token = "rotated"                                             # the service drops the session
        assert wait_for(lambda: not wx.state()["linked"]) and "expired" in wx.state()["error"]
    finally:
        wx.stop()
        api.server.shutdown()


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """A pretend home directory, and service start/stop recorded instead of run."""
    from pathlib import Path
    from tinyagent import instances
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(instances, "START_WAIT", 0)
    calls = []
    monkeypatch.setattr(instances, "start_service", lambda home: calls.append(("start", home.name)) or "systemd")
    monkeypatch.setattr(instances, "stop_service", lambda home: calls.append(("stop", home.name)))
    load_config(tmp_path / ".tinyagent")
    return tmp_path, calls


def test_instances_add_list_remove(fake_home):
    from tinyagent import instances
    tmp, calls = fake_home
    assert [i["name"] for i in instances.list_instances()] == ["main"]
    made = instances.add(" Ann ", "tailscale")
    assert made["name"] == "ann" and made["home"] == str(tmp / ".tinyagent-ann") and made["port"] >= 8788
    cfg = load_config(tmp / ".tinyagent-ann")
    assert cfg.web.port == made["port"] and cfg.web.listen == "tailscale"
    second = instances.add("bob")
    assert second["port"] != made["port"] and second["port"] != 8787          # no two share a port
    assert [(i["name"], i["running"]) for i in instances.list_instances()] == [("main", False), ("ann", False), ("bob", False)]
    assert instances.name_of(tmp / ".tinyagent-ann") == "ann" and instances.name_of(tmp / ".tinyagent") == "main"
    assert instances.service_name(tmp / ".tinyagent-ann") == "tinyagent-ann"
    path, unit = instances.service_file(tmp / ".tinyagent-ann")
    assert str(tmp / ".tinyagent-ann") in unit and "ann" in path.name

    for bad in ("ann", "main", "no/slash", "", "x" * 30):
        with pytest.raises(ValueError):
            instances.add(bad)
    assert instances.remove("ann") == tmp / ".tinyagent-ann"
    assert (tmp / ".tinyagent-ann" / "config.toml").exists()                   # data is kept
    assert calls == [("start", ".tinyagent-ann"), ("start", ".tinyagent-bob"), ("stop", ".tinyagent-ann")]
    with pytest.raises(ValueError):
        instances.remove("nobody")


def test_instance_lock_tells_running(fake_home):
    import fcntl
    from tinyagent import instances
    tmp, _ = fake_home
    home = tmp / ".tinyagent"
    assert instances.is_running(home) is False
    with open(home / "tinyagent.lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert instances.is_running(home) is True
    assert instances.is_running(home) is False


def test_cli_instance_option_selects_the_home(fake_home, capsys, monkeypatch):
    from tinyagent import cli, instances
    tmp, _ = fake_home
    monkeypatch.delenv("TINYAGENT_HOME", raising=False)
    cli.main(["instance", "add", "ann"])
    out = capsys.readouterr().out
    assert "called ann" in out and "/?token=" in out
    cli.main(["-i", "ann", "doctor"])
    assert str(tmp / ".tinyagent-ann") in capsys.readouterr().out
    monkeypatch.delenv("TINYAGENT_HOME", raising=False)
    cli.main(["instance", "list"])
    listing = capsys.readouterr().out
    assert "main" in listing and "ann" in listing


def test_web_can_add_and_remove_an_instance(fake_home, tmp_path, monkeypatch):
    from tinyagent import web
    tmp, calls = fake_home
    cfg = load_config(tmp / ".tinyagent")
    hub = web.Hub(cfg, Store(cfg.db_path), {})
    made = hub.act("instance-add", {"name": "ann", "_host": "jetson.example.ts.net:8787"})
    other = load_config(tmp / ".tinyagent-ann")
    assert made["url"] == f"http://jetson.example.ts.net:{other.web.port}/?token={web.token(other)}"
    assert web.token(other) != web.token(cfg)                                  # each has its own key
    listed = hub.state()["instances"]
    assert [(i["name"], i["current"]) for i in listed] == [("main", True), ("ann", False)]
    assert "token" not in json.dumps(listed)                                   # never listed afterwards
    # The main page is the machine's admin page and can let its holder into the others; not the reverse.
    from tinyagent import instances
    with pytest.raises(ValueError):
        hub.act("instance-open", {"name": "ann"})                              # not running
    monkeypatch.setattr(instances, "is_running", lambda home: True)
    assert hub.act("instance-open", {"name": "ann", "_host": "box:8787"})["url"] == \
        f"http://box:{other.web.port}/?token={web.token(other)}"
    assert hub.state()["admin"] is True
    theirs = web.Hub(other, Store(other.db_path), {})
    assert theirs.state()["admin"] is False
    for name in ("main", "ann", "nobody"):
        with pytest.raises(ValueError):
            theirs.act("instance-open", {"name": name})
    with pytest.raises(ValueError):
        hub.act("instance-open", {"name": "nobody"})
    with pytest.raises(ValueError):
        hub.act("instance-remove", {"name": "main"})
    hub.act("instance-remove", {"name": "ann"})
    assert calls[-1] == ("stop", ".tinyagent-ann")


def test_router_picks_the_channel_by_chat_id():
    from tinyagent.channels import Router, channel_of, label_of

    class Ch:
        def __init__(self, connected=True):
            self.connected, self.out = connected, []

        def send(self, chat_id, text):
            self.out.append((chat_id, text))

        def owner_chats(self):
            return ["owner"]

    assert [channel_of(c) for c in ("tg:1", "wx:abc", "cli:x", "1@g.us")] == ["telegram", "wechat", "cli", "whatsapp"]
    assert label_of("tg:1") == "Telegram"
    router, wa, tg = Router(), Ch(), Ch(connected=False)
    router.add("whatsapp", wa)
    router.add("telegram", tg)
    router.send("1@g.us", "a")
    router.send("tg:5", "b")
    assert wa.out == [("1@g.us", "a")] and tg.out == [("tg:5", "b")]
    assert router.connected("1@g.us") and not router.connected("tg:5") and not router.connected("wx:1")
    assert router.owner_chats() == ["owner"]                       # only from channels that are online
    with pytest.raises(RuntimeError):
        router.send("wx:1", "c")


def test_a_retired_model_falls_back_to_the_default(env, monkeypatch):
    from tinyagent import backends
    cfg, store, app, sent = env
    cfg.backend, cfg.codex.model = "codex", "gpt-retired"
    monkeypatch.setattr(backends, "available", lambda cfg_: ["codex"])
    backends.model_problems.clear()
    calls = []

    def fake_codex(cfg_, req):
        calls.append(req.default_model)
        if not req.default_model:
            raise backends.BackendError("The model gpt-retired does not exist")
        return "hello from the default model"

    monkeypatch.setitem(backends.RUNNERS, "codex", fake_codex)
    app.handle(me("hi"))
    assert calls == [False, True]                                  # tried as set, then without the name
    assert sent[0][1] == "hello from the default model"            # the person still gets an answer…
    assert sent[1][0] == "owner" and "gpt-retired" in sent[1][1] and "default model" in sent[1][1]   # …and is told
    app.handle(me("again"))
    assert len(sent) == 3                                          # told once, not on every message
    assert backends.model_problems["codex"]["model"] == "gpt-retired"

    def dead(cfg_, req):                                           # not the model's fault: report the real error
        raise backends.BackendError("Not logged in")

    monkeypatch.setitem(backends.RUNNERS, "codex", dead)
    with pytest.raises(backends.BackendError, match="Not logged in"):
        backends.run(cfg, "codex", backends.Request("s", "p", 0, "t"))
    cfg.codex.model = ""
    monkeypatch.setitem(backends.RUNNERS, "codex", lambda c, r: "fine")
    backends.model_problems.clear()


def test_codex_errors_are_reported_as_a_sentence(env, monkeypatch):
    import subprocess
    from tinyagent import backends
    cfg = env[0]
    events = "\n".join([
        '{"type":"thread.started","thread_id":"t"}',
        '{"type":"error","message":"Model metadata not found. Defaulting to fallback metadata."}',
        '{"type":"turn.failed","error":{"message":"The model is not supported when using Codex with a ChatGPT account."}}',
    ])
    monkeypatch.setattr(backends, "_run", lambda cmd, stdin, cfg_: subprocess.CompletedProcess(cmd, 1, events, ""))
    with pytest.raises(backends.BackendError) as caught:
        backends.run_codex(cfg, backends.Request("s", "p", 0, "t"))
    assert str(caught.value) == "The model is not supported when using Codex with a ChatGPT account."


def test_health_check_tells_the_owner_about_changes(env, monkeypatch):
    from tinyagent import backends
    from tinyagent.health import Health
    cfg, store, app, sent = env
    monkeypatch.setattr(backends, "available", lambda cfg_: ["claude", "codex"])
    working = {"claude": True, "codex": True}

    def runner(name):
        def go(cfg_, req):
            assert req.tools is False
            if not working[name]:
                raise backends.BackendError("Not logged in · Please run /login")
            return "OK"
        return go

    monkeypatch.setitem(backends.RUNNERS, "claude", runner("claude"))
    monkeypatch.setitem(backends.RUNNERS, "codex", runner("codex"))
    health = Health(app)
    assert all(s["ok"] for s in health.check().values()) and sent == []     # all well: say nothing

    working["claude"] = False
    health.check()
    assert len(sent) == 1 and sent[0][0] == "owner"
    assert "claude has stopped answering" in sent[0][1] and "using codex meanwhile" in sent[0][1]
    health.check()
    assert len(sent) == 1                                                   # no nagging while it stays down
    assert health.state()["claude"]["ok"] is False

    working["codex"] = False
    health.check()
    assert "cannot answer until this is fixed" in sent[-1][1] and "codex login" in sent[-1][1]
    working.update(claude=True, codex=True)
    health.check()
    assert [m[1] for m in sent[-2:]] == ["✅ claude is answering again.", "✅ codex is answering again."]


def test_failed_task_is_reported_once(env, monkeypatch):
    from tinyagent import backends
    cfg, store, app, sent = env
    app.handle(me("hi"))
    conv = store.chat("me")["conv_id"]
    sent.clear()

    def boom(*a, **k):
        raise backends.BackendError("quota")

    monkeypatch.setattr(backends, "complete", boom)
    tid = store.add_task(conv, "Xiao", "agent", "morning news digest", "", time.time() - 1)
    scheduler = Scheduler(app)
    scheduler.tick()
    assert len(sent) == 1 and sent[0][0] == "owner" and f"#{tid}" in sent[0][1] and "morning news" in sent[0][1]
    scheduler.tick(now=time.time() + 120)                                   # the retry fails too: no second notice
    assert len(sent) == 1


def test_split_text():
    assert split_text("a" * 10, 100) == ["a" * 10]
    parts = split_text("line\n" * 2000, 3500)
    assert all(len(p) <= 3500 for p in parts) and "".join(parts).count("line") == 2000


def test_web_list_page(ui):
    call, cfg, store, tok, base = ui
    hub_state = lambda: call("/api/state")[1]["items"]
    assert hub_state() == []
    call("/api/item-save", {"title": " Swim kit ", "due": "2027-03-03T08:15", "who": "Aster"})
    call("/api/item-save", {"title": "Renew passport"})
    assert call("/api/item-save", {"title": "  "})[0] == 400
    assert call("/api/item-save", {"title": "x", "due": "03/03/2027"})[0] == 400
    first, second = hub_state()
    assert first == {"id": 1, "title": "Swim kit", "due": "2027-03-03T08:15", "who": "Aster",
                     "source": "settings page", "done": False}
    assert second["title"] == "Renew passport" and second["due"] == ""
    call("/api/item-save", {"id": 1, "title": "Swim kit and towel", "due": "2027-03-04", "who": ""})
    call("/api/item-done", {"id": 2, "done": True})
    items = hub_state()
    assert (items[0]["title"], items[0]["due"], items[0]["who"]) == ("Swim kit and towel", "2027-03-04", "")
    assert items[1]["done"] is True                                   # ticked off, still shown for a while
    call("/api/item-done", {"id": 2, "done": False})
    call("/api/item-delete", {"id": 1})
    assert [i["id"] for i in hub_state()] == [2] and len(call("/api/state")[1]["today"]) == 10


def test_web_overview_rule_order_and_own_cookie(ui, env):
    import urllib.request
    from tinyagent import web
    call, cfg, store, tok, base = ui
    conv = store.enable_chat("123@g.us", "trigger", "Family")["conv_id"]
    store.add_message(conv, "user", "Ann", "hi", "123@g.us")
    store.add_message(conv, "assistant", "tinyagent", "hello", "123@g.us")
    store.add_memory(conv, "Ann", "likes tea")
    store.add_task(conv, "Ann", "agent", "water the plants", "", time.time() + 3600)
    over = call("/api/state")[1]["overview"]
    assert (over["sent_today"], over["sessions_today"], over["memories"]) == (1, 1, 1)
    assert over["tasks"][0]["prompt"] == "water the plants" and over["tasks"][0]["where"] == "Family"

    # Two agents on one machine share a host, so each page keeps its own cookie.
    req = urllib.request.Request(base + "/api/state", headers={"Cookie": f"{web.COOKIE}_{cfg.web.port}={tok}"})
    assert urllib.request.urlopen(req).status == 200


def test_mail_rules_can_be_reordered(env):
    from tinyagent.mail import MailBook
    cfg, store, app, sent = env
    book = MailBook(cfg, store)
    ids = [book.save_rule({"name": n})["id"] for n in ("a", "b", "c")]
    book.move_rule(ids[2], -1)
    book.move_rule(ids[0], -1)                      # already first: stays
    assert [r["name"] for r in MailBook(cfg, store).rules] == ["a", "c", "b"]
    book.move_rule(ids[0], 1)
    assert [r["name"] for r in book.rules] == ["c", "a", "b"]
    with pytest.raises(ValueError):
        book.move_rule("nope", 1)


def test_voice_messages_become_text(env, monkeypatch):
    from tinyagent import voice
    cfg, store, app, sent = env
    monkeypatch.setattr(voice, "transcribe", lambda cfg, path: "remind me to call the dentist" if path.exists() else "")
    assert voice.hear(cfg, b"OggS....", "V1", 12) == "[voice message] remind me to call the dentist"
    assert not list(cfg.media_dir.glob("V1*"))                            # the recording is not kept
    assert "longer than 10 minutes" in voice.hear(cfg, b"OggS", "V2", 900)
    monkeypatch.setattr(voice, "transcribe", lambda cfg, path: "")
    assert "no speech" in voice.hear(cfg, b"OggS", "V3", 3)
    monkeypatch.undo()
    monkeypatch.setattr(voice, "installed", lambda: False)
    said = voice.hear(cfg, b"OggS", "V4", 3)                              # never raises: the agent says why
    assert said.startswith("[a voice message that could not be listened to") and "tinyagent-bot[voice]" in said


def test_telegram_voice_message(env, monkeypatch):
    from tinyagent import telegram
    cfg, store, app, sent = env
    cfg.telegram.owners = ["7"]
    tg = telegram.Telegram(cfg, store, app)
    tg.username, tg.bot_id = "bot", 99
    heard = []
    monkeypatch.setattr(tg, "fetch", lambda file_id: (b"OggS", {"file_unique_id": "u1"}))
    monkeypatch.setattr(telegram, "hear", lambda cfg, data, key, seconds: (heard.append((key, seconds)), "[voice message] what is on today")[1])
    voice_msg = {"chat": {"id": 7, "type": "private"}, "from": {"id": 7, "first_name": "Xiao"},
                 "voice": {"file_id": "f1", "file_unique_id": "u1", "duration": 4}}
    tg.handle(voice_msg)
    assert heard == [] and sent == []                                     # a chat the agent does not work in
    store.enable_chat("tg:7", "always", "Xiao")
    tg.handle(voice_msg)
    assert heard == [("tg-u1", 4)] and len(sent) == 1
    assert "[voice message] what is on today" in store.recent_messages(store.chat("tg:7")["conv_id"], 5)[0]["text"]
    cfg.voice.enabled = False
    tg.handle(voice_msg)
    assert len(heard) == 1                                                # switched off: not listened to
    cfg.voice.enabled = True
    store.enable_chat("tg:-5", "trigger", "Family")
    group = dict(voice_msg, chat={"id": -5, "type": "group", "title": "Family"})
    tg.handle(group)
    assert len(heard) == 1                                                # a group that answers only when called
    tg.handle(dict(group, reply_to_message={"from": {"id": 99}}))
    assert len(heard) == 2                                                # unless it is a reply to the agent


def test_daily_briefing(env, monkeypatch):
    from datetime import datetime
    from tinyagent import backends, brief
    from tinyagent.scheduler import Scheduler
    cfg, store, app, sent = env
    asked = []
    monkeypatch.setattr(backends, "complete", lambda cfg, req, preferred="": (asked.append(req), ("Good morning!", "echo"))[1])
    at = lambda h, m=0: datetime(2027, 1, 5, h, m, tzinfo=cfg.tz).timestamp()
    store.enable_chat("me", "always", "Me")
    conv = store.chat("me")["conv_id"]
    assert not brief.due(app, at(8))                                      # off until switched on
    cfg.brief.enabled, cfg.brief.chat, cfg.brief.time = True, "me", "07:30"
    assert not brief.due(app, at(7)) and brief.due(app, at(7, 30)) and not brief.due(app, at(14))

    assert brief.facts(app, at(8)) == {}
    sched = Scheduler(app)
    sched.tick(at(8))
    assert sent == [] and asked == []                                     # nothing to say, nothing sent
    assert not brief.due(app, at(9))                                      # and not tried again today

    store.kv_delete("brief:sent")
    store.add_item("Library books", "2027-01-03", "Caroline")
    store.add_item("Piano recital", "2027-01-05T16:30")
    store.add_item("Spring form", "2027-01-09")
    store.add_item("Summer camp", "2027-03-01")
    store.add_item("Buy stamps")
    store.add_task(conv, "Xiao", "message", "Call the dentist", "", at(15))
    store.add_task(conv, "Xiao", "message", "Tomorrow's thing", "", at(15) + 86400)
    store.add_doc("Vision plan", "vision", "", "2027-01-20", "Xiao")
    store.add_doc("Home policy", "home", "", "2027-09-01", "Xiao")
    mail_id = store.add_message(conv, "assistant", "tinyagent/email", "📬 *School* — picture day is Friday", "me")
    old_id = store.add_message(conv, "assistant", "tinyagent/email", "📬 last week's news", "me")
    store._run("UPDATE messages SET ts = ? WHERE id = ?", at(7) - 3600, mail_id)
    store._run("UPDATE messages SET ts = ? WHERE id = ?", at(7) - 3 * 86400, old_id)
    found = brief.facts(app, at(8))
    assert found == {
        "Overdue on the list": ["Sun 2027-01-03 — Library books (Caroline)"],
        "On the list today": ["Tue 2027-01-05 16:30 — Piano recital"],
        "On the list in the next 7 days": ["Sat 2027-01-09 — Spring form"],
        "Reminders and jobs set for today": ["15:00 — Call the dentist (in Me)"],
        "Kept documents running out": ["Vision plan — ends 2027-01-20"],
        "Email summaries sent in the last 24 hours": ["📬 *School* — picture day is Friday"]}
    sched.tick(at(8))
    assert sent == [("me", "Good morning!")] and len(asked) == 1
    assert asked[0].tools is False and "Piano recital" in asked[0].prompt and "Tuesday, 2027-01-05" in asked[0].prompt
    assert store.recent_messages(conv, 1)[0]["sender"] == "tinyagent/briefing"
    sched.tick(at(8, 5))
    assert len(sent) == 1                                                 # once a day

    cfg.brief.items = cfg.brief.mail = False
    cfg.brief.extra, cfg.brief.language = "Add the weather in Chicago", "Chinese"
    assert list(brief.facts(app, at(8))) == ["Reminders and jobs set for today", "Kept documents running out"]
    brief.send(app, at(8))
    assert asked[1].tools is True and "weather in Chicago" in asked[1].prompt and "Chinese" in asked[1].system

    def broken(cfg, req, preferred=""):
        raise backends.BackendError("no model")
    monkeypatch.setattr(backends, "complete", broken)
    text = brief.send(app, at(8))                                         # the facts still go out
    assert text.startswith("☀️ Tuesday, January 5") and "• 15:00 — Call the dentist (in Me)" in text
    cfg.brief.chat = "nobody"
    with pytest.raises(ValueError):
        brief.send(app, at(8))


def test_web_briefing_and_voice_settings(ui, env, monkeypatch):
    from tinyagent import backends
    call, cfg, store, tok, base = ui
    _, _, app, sent = env
    state = call("/api/state")[1]
    assert state["settings"]["brief.enabled"] is False and state["settings"]["voice.model"] == "small"
    assert set(state["voice"]) == {"installed", "install"}
    assert call("/api/settings", {"changes": {"brief.time": "7am"}})[0] == 400
    assert call("/api/settings", {"changes": {"voice.model": "huge"}})[0] == 400
    assert call("/api/brief-now", {})[0] == 400                           # no chat chosen yet
    store.enable_chat("me", "always", "Me")
    assert call("/api/settings", {"changes": {"brief.enabled": True, "brief.time": "06:45", "brief.chat": "me",
                                              "voice.model": "base", "voice.language": "zh"}})[0] == 200
    assert (cfg.brief.time, cfg.brief.chat, cfg.voice.model) == ("06:45", "me", "base")
    monkeypatch.setattr(backends, "complete", lambda cfg, req, preferred="": ("Nothing today.", "echo"))
    assert call("/api/brief-now", {})[0] == 200
    assert sent == [("me", "Nothing today.")]                             # asked for, so sent even on an empty day


def test_files_go_back_to_the_chat(env, monkeypatch):
    from tinyagent import backends
    from tinyagent.docs import Library, receive
    cfg, store, app, sent = env
    files = []
    app._send_file = lambda chat, path, name, caption: files.append((chat, Path(path).name, name, caption))
    cfg.reply_prefix = "🤖 "
    app.handle(msg("me", "Xiao", "hello", is_self_chat=True, is_owner=True, from_me=True))
    store.enable_chat("fam@g.us", "always", "Family")
    sent.clear()
    pdf = receive(cfg, tiny_pdf(["Vision plan V-1"]), "vision.pdf", "M1")
    doc = Library(cfg, store).save([pdf], "Vision plan", "vision", "", "", who="Xiao")
    photo = cfg.media_dir / "ABC123.jpg"
    photo.write_bytes(b"jpg")
    (cfg.workspace / "table.csv").write_text("a,b")
    secret = cfg.home / "config.toml"
    mine, family = Tools(cfg, store, 1, "Xiao", "me"), Tools(cfg, store, 2, "Ann", "fam@g.us")

    assert "vision.pdf will be sent" in mine.call("file_send", {"ref": f"#{doc}", "caption": "your plan"})
    assert "ABC123.jpg" in mine.call("file_send", {"ref": str(photo)})
    assert "table.csv" in mine.call("file_send", {"ref": "table.csv"})          # relative to the working folder
    for bad in (str(secret), "../config.toml", "/etc/hosts", "#9", f"#{doc}/2", str(cfg.workspace)):
        with pytest.raises(ValueError):
            mine.call("file_send", {"ref": bad})
    link = cfg.workspace / "sneaky.txt"
    link.symlink_to(secret)
    with pytest.raises(ValueError):
        mine.call("file_send", {"ref": str(link)})                               # a link out of the folder
    with pytest.raises(ValueError, match="not open"):
        family.call("file_send", {"ref": f"#{doc}"})                             # the library is closed there
    with pytest.raises(ValueError, match="not open"):
        family.call("file_send", {"ref": str(cfg.docs_dir / f"{doc}-1-vision.pdf")})
    with pytest.raises(ValueError):
        Tools(cfg, store, 1, "Xiao", "").call("file_send", {"ref": "table.csv"})  # no chat to send to
    assert [r["name"] for r in store.queued_files("me")] == ["vision.pdf", "ABC123.jpg", "table.csv"]
    for _ in range(2):
        mine.call("file_send", {"ref": "table.csv"})
    with pytest.raises(ValueError, match="at most 5"):
        mine.call("file_send", {"ref": "table.csv"})

    # What was queued before a reply started is dropped; what the model queues during it goes out after the text.
    def answer(cfg_, req, preferred=""):
        assert store.queued_files("me") == []
        Tools(cfg, store, req.conv_id, req.actor, req.chat_id).call("file_send", {"ref": f"#{doc}", "caption": "your plan"})
        Tools(cfg, store, req.conv_id, req.actor, req.chat_id).call("file_send", {"ref": "table.csv"})
        return "Here it is.", "echo"
    monkeypatch.setattr(backends, "complete", answer)
    app.handle(msg("me", "Xiao", "send me the vision plan", is_self_chat=True, is_owner=True, from_me=True))
    assert sent == [("me", "🤖 Here it is.")]
    assert files == [("me", f"{doc}-1-vision.pdf", "vision.pdf", "🤖 your plan"), ("me", "table.csv", "table.csv", "🤖 table.csv")]
    last = [r["text"] for r in store.recent_messages(store.chat("me")["conv_id"], 2)]
    assert last == ["Here it is.", "[sent file: vision.pdf]\n[sent file: table.csv]"]
    assert store.queued_files("me") == []

    def broken(chat, path, name, caption):
        raise RuntimeError("upload failed")
    app._send_file, sent[:] = broken, []
    app.handle(msg("me", "Xiao", "again", is_self_chat=True, is_owner=True, from_me=True))
    assert sent[0] == ("me", "🤖 Here it is.") and "could not send the file vision.pdf: upload failed" in sent[1][1]


def test_telegram_sends_files(env, monkeypatch):
    import urllib.request
    from tinyagent import telegram
    cfg, store, app, sent = env
    cfg.telegram.token = "T"
    tg = telegram.Telegram(cfg, store, app)
    seen = []

    class Answer:
        def __init__(self, body): self.body = body
        def read(self): return self.body
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake(req, timeout=0):
        seen.append((req.full_url, req.get_header("Content-type"), req.data))
        return Answer(b'{"ok": true, "result": {}}')
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    pdf, jpg = cfg.media_dir / "a.pdf", cfg.media_dir / "b.jpg"
    pdf.write_bytes(b"%PDF-1.4 body"), jpg.write_bytes(b"jpegbytes")
    tg.send_file("tg:42", str(pdf), 'my "plan".pdf', "🤖 your plan")
    tg.send_file("tg:42", str(jpg), "b.jpg")
    url, kind, body = seen[0]
    assert url.endswith("/botT/sendDocument") and kind.startswith("multipart/form-data; boundary=")
    boundary = kind.split("boundary=")[1].encode()
    assert body.count(b"--" + boundary) == 4 and body.endswith(b"--" + boundary + b"--\r\n")
    assert b'name="chat_id"\r\n\r\n42\r\n' in body and "🤖 your plan".encode() in body
    assert b"filename=\"my 'plan'.pdf\"" in body and b"Content-Type: application/pdf\r\n\r\n%PDF-1.4 body\r\n" in body
    assert seen[1][0].endswith("/sendPhoto") and b'name="photo"' in seen[1][2] and b'name="caption"' not in seen[1][2]
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: Answer(b'{"ok": false, "description": "too big"}'))
    with pytest.raises(telegram.TelegramError, match="too big"):
        tg.send_file("tg:42", str(pdf), "a.pdf")
