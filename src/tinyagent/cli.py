"""Command line entry point."""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from . import __version__, backends
from .config import load_config
from .store import Store

def cmd_init(args) -> None:
    cfg = load_config()
    print(f"Data directory: {cfg.home}\nConfig:         {cfg.config_path}")
    cmd_doctor(args)


def cmd_doctor(args) -> None:
    cfg = load_config()
    print(f"tinyagent {__version__} · home {cfg.home} · timezone {cfg.timezone}")
    for name in backends.BACKENDS:
        binary = shutil.which(getattr(cfg, name).bin)
        if not binary:
            print(f"  {name}: not installed")
            continue
        try:
            version = subprocess.run([binary, "--version"], capture_output=True, text=True,
                                     timeout=20).stdout.strip()
        except Exception as exc:
            version = f"? ({exc})"
        print(f"  {name}: {version} ({binary})")
    order = backends.order(cfg)
    print(f"  backend order: {' → '.join(order) if order else 'NONE — install claude or codex and log in'}")
    print(f"  WhatsApp: {'session file present (linked if you finished `tinyagent login`)' if cfg.wa_db_path.exists() else 'not linked — run `tinyagent login`'}")
    store = Store(cfg.db_path)
    print(f"  chats: {len(store.all_chats())}")


def _lock(cfg):
    """One running agent per data directory: a second WhatsApp connection silently
    kicks the first off and two Telegram pollers steal each other's messages, so
    refuse to start instead."""
    import fcntl
    handle = open(cfg.home / "tinyagent.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(f"tinyagent is already running from {cfg.home} (the service?).\n"
                 "Stop it first (`systemctl --user stop tinyagent`), or use `tinyagent chat`, "
                 "which works alongside it.")
    return handle


def _stop_on_signal(wa) -> None:
    def on_stop(signum, frame):
        wa._quit = True  # tell the reconnect loop this is a shutdown, not a restart
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)


def cmd_login(args) -> None:
    cfg = load_config()
    args.lock = _lock(cfg)
    from .whatsapp import WhatsApp
    wa = WhatsApp(cfg, Store(cfg.db_path), pair_phone=args.phone or "", login_only=True)
    _stop_on_signal(wa)
    wa.run()


def cmd_run(args) -> None:
    from . import web
    from .channels import Router
    from .core import App
    from .mail import MailWatcher
    from .scheduler import Scheduler
    from .telegram import Telegram
    from .wechat import WeChat
    from .whatsapp import WhatsApp

    cfg = load_config()
    args.lock = _lock(cfg)
    store = Store(cfg.db_path)
    router = Router()
    app = App(cfg, store, send=router.send, typing=router.typing,
              owner_chats=router.owner_chats, connected=router.connected, send_file=router.send_file)
    wa = WhatsApp(cfg, store, app, pair_phone=args.phone or "")
    telegram = Telegram(cfg, store, app)
    wechat = WeChat(cfg, store, app)
    router.add("whatsapp", wa)
    router.add("telegram", telegram)
    router.add("wechat", wechat)
    _stop_on_signal(wa)

    telegram.start()
    wechat.start()
    scheduler = Scheduler(app)
    scheduler.start()
    mail = MailWatcher(app)
    mail.start()  # idles until email is switched on in the settings
    from .health import Health
    health = Health(app)
    health.start()
    if cfg.web.enabled:
        web.serve(web.Hub(cfg, store, router.channels, mail, health, app))
    try:
        wa.run()  # the main thread belongs to WhatsApp, which also idles when switched off
    finally:
        scheduler.stop()
        telegram.stop()
        wechat.stop()
    if wa.failed:
        sys.exit(1)


def cmd_chat(args) -> None:
    """Talk to the agent in the terminal — same brain, no WhatsApp."""
    from .core import App, Incoming
    from .scheduler import Scheduler
    cfg = load_config()
    if args.backend:
        cfg.backend = args.backend
    cfg.reply_prefix = ""
    app = App(cfg, Store(cfg.db_path), send=lambda chat, text: print(f"\n[{chat}] {text}\n", flush=True),
              owner_chats=lambda: [f"cli:{args.chat}"],
              send_file=lambda chat, path, name, caption: print(f"\n[{chat}] (file) {path}\n", flush=True))

    def feed(text: str) -> None:
        app.handle(Incoming(chat_id=f"cli:{args.chat}", sender=args.name, text=text, is_owner=True,
                            is_self_chat=not args.guest, channel="a terminal chat"))

    if args.message:
        app.background = lambda fn: fn()  # we exit right after, so finish side jobs first
        feed(args.message)
        return
    scheduler = Scheduler(app, interval=5)
    scheduler.start()
    print(f"tinyagent chat as {args.name} in cli:{args.chat} — /help for commands, Ctrl-D to quit")
    try:
        while True:
            feed(input("> "))
    except (EOFError, KeyboardInterrupt):
        print()


def cmd_tick(args) -> None:
    """Run due scheduled tasks once, printing deliveries (for testing)."""
    from .core import App
    from .scheduler import Scheduler
    cfg = load_config()
    cfg.reply_prefix = ""
    app = App(cfg, Store(cfg.db_path), send=lambda chat, text: print(f"[{chat}] {text}", flush=True))
    print(f"ran {Scheduler(app).tick()} task(s)")


def cmd_sessions(args) -> None:
    """List every session: who is in it and how much it holds."""
    from .schedule import fmt_time
    cfg = load_config()
    store = Store(cfg.db_path)
    chats: dict[int, list[str]] = {}
    for c in store.all_chats():
        label = f"{c['name'] or '?'} <{c['chat_id']}>" + ("" if c["enabled"] else " (disabled)")
        chats.setdefault(c["conv_id"], []).append(label)
    rows = [r for r in store.conversations() if r["messages"] or r["id"] in chats]
    if not rows:
        print("No sessions yet.")
        return
    for r in rows:
        print(f"session {r['id']}: {r['messages']} messages, {r['memories']} memories, "
              f"{r['tasks']} tasks · last active {fmt_time(r['last_ts'], cfg.tz)}"
              f" · backend {r['backend'] or cfg.backend}")
        for label in chats.get(r["id"], ["(no chat attached)"]):
            print(f"    {label}")
    print("\n`tinyagent show <session>` prints its memories, tasks and recent messages.")


def cmd_show(args) -> None:
    """Print one session's memories, tasks and recent messages."""
    from .mcp_server import format_tasks
    from .schedule import fmt_time
    cfg = load_config()
    store = Store(cfg.db_path)
    conv = store.conversation(args.session)
    if conv is None:
        sys.exit(f"No session {args.session}. `tinyagent sessions` lists them.")
    print(f"== session {args.session} ==")
    print("\n-- memories --")
    for m in store.memories(args.session):
        print(f"#{m['id']} [{m['author']}, {fmt_time(m['ts'], cfg.tz)[:10]}] {m['text']}")
    print("\n-- topics --")
    current = store.current_topic(args.session)
    for t in store.topics(args.session):
        print(f"{'→' if t['name'] == current else ' '} {t['name']}: {t['messages']} messages"
              + (f" — {t['summary'].splitlines()[0][:90]}" if t["summary"].strip() else ""))
    print("\n-- scheduled tasks --")
    print(format_tasks(store, cfg, args.session) or "(none)")
    print(f"\n-- last {args.messages} messages --")
    marked = False
    for r in store.messages(args.session, args.messages):
        if not marked and conv["cutoff"] and r["ts"] > conv["cutoff"]:
            print("        ---- context the model currently sees starts here ----")
            marked = True
        who = (r["sender"] or r["role"]) + (f" #{r['topic']}" if r["topic"] else "")
        text = r["text"] if args.full else r["text"].replace("\n", " ")[:200]
        print(f"[{fmt_time(r['ts'], cfg.tz)[5:16]}] {who}: {text}")


def cmd_web(args) -> None:
    """Print the address of the settings page (it is served by `tinyagent run`)."""
    from . import web
    from .config import save_settings
    cfg = load_config()
    if args.listen:
        save_settings(cfg, {"web.listen": "tailscale" if args.listen == "tailscale" else "127.0.0.1"})
        print(f"The settings page will listen on {args.listen} after a restart "
              "(systemctl --user restart tinyagent).\n")
    if not cfg.web.enabled:
        sys.exit("The web UI is switched off ([web] enabled = false in config.toml).")
    links = web.urls(cfg)
    print("Open the settings page (the link signs this browser in; keep it private):\n")
    print(f"  on this machine:   {links[0]}")
    for link in links[1:]:
        print(f"  on your tailnet:   {link}")
    if len(links) == 1:
        print(f"\nFrom another computer, tunnel it over SSH and open the first link there:\n"
              f"  ssh -L {cfg.web.port}:127.0.0.1:{cfg.web.port} <this-machine>\n"
              "or serve it to your own Tailscale devices with:  tinyagent web --listen tailscale")
    print("\nThe page is served while tinyagent is running (`tinyagent run`, or the service).")


def cmd_mail(args) -> None:
    """Check the mailboxes: sign in to each and show which rule its newest mail would go to. Posts nothing."""
    from .core import App
    from .mail import MailWatcher, parse
    cfg = load_config()
    store = Store(cfg.db_path)
    watcher = MailWatcher(App(cfg, store, send=lambda chat, text: None))
    book = watcher.book
    print(f"Email is {'on' if cfg.mail.enabled else 'OFF (switch it on in the settings page)'} · "
          f"{len(book.accounts)} mailbox(es), {len(book.rules)} rule(s)")
    for rule in book.rules:
        account = book.account(rule["account"])
        chat = store.chat(rule["chat"]) if rule["chat"] else None
        how = f"daily digest at {rule['time']}" if rule["mode"] == "digest" else "each email"
        print(f"  rule {rule['name']}: {account['user'] if account else 'any mailbox'}"
              f"{' from ' + ', '.join(rule['senders']) if rule['senders'] else ''}"
              f"{(' OR' if rule.get('match') == 'any' else ' AND') if rule['senders'] and rule['subjects'] else ''}"
              f"{' subject ' + ', '.join(rule['subjects']) if rule['subjects'] else ''}"
              f"{' but not ' + ', '.join(rule['exclude']) if rule.get('exclude') else ''}"
              f" → {how} → {(chat['name'] or rule['chat']) if chat else 'no chat yet'}")
    if not book.accounts:
        print("No mailbox yet. Add one on the settings page (`tinyagent web`).")
    for account in book.accounts:
        print(f"\n{account['user']} on {account['host']} · folder {account['folder']}")
        try:
            box = watcher.connect(account)
        except Exception as exc:
            print(f"  could not sign in: {exc}")
            continue
        try:
            typ, data = box.select(account["folder"], readonly=True)
            if typ != "OK":
                print(f"  could not open folder {account['folder']!r}")
                continue
            typ, data = box.uid("search", None, "ALL")
            uids = (data[0] or b"").split()
            print(f"  signed in; {len(uids)} message(s); newest:")
            for uid in uids[-5:][::-1]:
                head = watcher._fetch(box, int(uid), "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])")
                if head:
                    mail = parse(head)
                    rule = book.match(account, mail)
                    print(f"    {mail.sender[:32]:32}  {mail.subject[:48]:48}  → {rule['name'] if rule else '(no rule: ignored)'}")
        finally:
            box.logout()


def cmd_mcp(args) -> None:
    from .mcp_server import serve
    serve(load_config(), args.conv, args.actor, chat_id=args.chat)


def cmd_guide(args) -> None:
    """Print the installation guide written for a coding agent to follow."""
    from importlib.resources import files
    print(files("tinyagent").joinpath("guide.md").read_text(encoding="utf-8"))


def cmd_service(args) -> None:
    """Print or install what keeps `tinyagent run` alive: systemd on Linux, launchd on macOS."""
    from . import instances
    cfg = load_config()
    target, content = instances.service_file(cfg.home)
    if not args.install:
        print(content)
        print(f"# `tinyagent service --install` writes this to {target}", file=sys.stderr)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    name = instances.service_name(cfg.home)
    if sys.platform == "darwin":
        label = instances.launchd_label(cfg.home)
        howto = (f"Start it with:\n  launchctl bootstrap gui/$(id -u) {target}\n"
                 f"Stop it with:\n  launchctl bootout gui/$(id -u)/{label}\n"
                 f"Logs: tail -f {cfg.home / 'tinyagent.log'}")
    else:
        howto = ("Start it with:\n"
                 f"  systemctl --user daemon-reload && systemctl --user enable --now {name}\n"
                 "  sudo loginctl enable-linger $USER   # keep it running after logout\n"
                 f"Logs: journalctl --user-unit {name} -f")
    print(f"Wrote {target}\n{howto}")


def cmd_instance(args) -> None:
    """Separate agents for separate people on this machine."""
    from . import instances, web
    if args.action == "list":
        current = load_config().home
        for i in instances.list_instances(current):
            print(f"{'*' if i['current'] else ' '} {i['name']:<12} {'running' if i['running'] else 'stopped':<8} "
                  f"port {i['port']:<6} {i['home']}")
        print("\nUse `tinyagent -i <name> <command>` to work with one, e.g. `tinyagent -i ann web`.")
        return
    if not args.name:
        sys.exit(f"Usage: tinyagent instance {args.action} <name>")
    try:
        if args.action == "add":
            listen = load_config().web.listen   # reachable the same way as the one you are using
            made = instances.add(args.name, listen)
            links = web.urls(load_config(instances.home_of(made["name"])))
            print(f"Started a separate agent called {made['name']} ({made['service']}), data in {made['home']}.\n"
                  "Open its settings page to link WhatsApp, Telegram or WeChat — give this link to its owner\n"
                  "and keep it private:\n")
            for link in links:
                print(f"  {link}")
            if made["service"] == "process":
                print("\nNo service manager was found, so it runs as a plain background process and will "
                      "not come back after a reboot.")
        else:
            home = instances.remove(args.name)
            print(f"Stopped {args.name} and removed its service. Its data is still in {home};\n"
                  "delete that directory to erase it, or `tinyagent instance add` the same name to bring it back.")
    except (ValueError, RuntimeError) as exc:
        sys.exit(str(exc))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="tinyagent", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("-i", "--instance", metavar="NAME",
                        help="work with another agent on this machine (see `tinyagent instance list`)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the data directory and config").set_defaults(fn=cmd_init)
    sub.add_parser("doctor", help="check backends and WhatsApp link").set_defaults(fn=cmd_doctor)
    p = sub.add_parser("login", help="link tinyagent to WhatsApp as a device, then exit")
    p.add_argument("--phone", help="your WhatsApp number with country code: get a typed code instead of a QR")
    p.set_defaults(fn=cmd_login)
    p = sub.add_parser("run", help="run the agent (WhatsApp + scheduler)")
    p.add_argument("--phone", help="pair by phone number if not linked yet")
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("chat", help="talk to the agent in this terminal")
    p.add_argument("-m", "--message", help="send one message and exit")
    p.add_argument("--name", default=os.environ.get("USER", "me"), help="who is speaking")
    p.add_argument("--chat", default="local", help="chat name (different names = different chats)")
    p.add_argument("--guest", action="store_true", help="not the owner's own chat (needs /enable)")
    p.add_argument("--backend", choices=["claude", "codex", "echo", "auto"])
    p.set_defaults(fn=cmd_chat)
    sub.add_parser("tick", help="run due scheduled tasks once").set_defaults(fn=cmd_tick)
    sub.add_parser("sessions", help="list sessions and the chats in them").set_defaults(fn=cmd_sessions)
    p = sub.add_parser("instance", help="separate agents for separate people: add, list, remove")
    p.add_argument("action", choices=["add", "list", "remove"])
    p.add_argument("name", nargs="?")
    p.set_defaults(fn=cmd_instance)
    p = sub.add_parser("web", help="print the address of the settings page")
    p.add_argument("--listen", choices=["local", "tailscale"],
                   help="serve the page on this machine only, or also to your tailnet")
    p.set_defaults(fn=cmd_web)
    sub.add_parser("mail", help="check the mailbox login and show the newest subjects").set_defaults(fn=cmd_mail)
    p = sub.add_parser("show", help="show a session's memories, tasks and recent messages")
    p.add_argument("session", type=int)
    p.add_argument("-n", "--messages", type=int, default=20, help="how many recent messages")
    p.add_argument("--full", action="store_true", help="do not shorten long messages")
    p.set_defaults(fn=cmd_show)
    sub.add_parser("guide", help="print the install guide for a coding agent to follow").set_defaults(fn=cmd_guide)
    p = sub.add_parser("service", help="print or install the background service (systemd / launchd)")
    p.add_argument("--install", action="store_true")
    p.set_defaults(fn=cmd_service)
    p = sub.add_parser("mcp", help="(internal) MCP tool server spawned by the backend CLI")
    p.add_argument("--conv", type=int, required=True)
    p.add_argument("--actor", default="")
    p.add_argument("--chat", default="")
    p.set_defaults(fn=cmd_mcp)

    args = parser.parse_args(argv)
    if args.instance:
        from . import instances
        os.environ["TINYAGENT_HOME"] = str(instances.home_of(instances.clean_name(args.instance)))
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.verbose:  # our own loggers only; whatsmeow at DEBUG is a firehose
        logging.getLogger("tinyagent").setLevel(logging.DEBUG)
    args.fn(args)


if __name__ == "__main__":
    main()
