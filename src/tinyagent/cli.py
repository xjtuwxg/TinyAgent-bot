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

UNIT = """\
[Unit]
Description=tinyagent — personal agent on WhatsApp
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={exe} run
Environment=TINYAGENT_HOME={home}
Environment=PATH={path}
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
"""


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
    """One WhatsApp connection per data directory: a second one silently kicks
    the first off, so refuse to start instead."""
    import fcntl
    handle = open(cfg.home / "tinyagent.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(f"tinyagent is already connected to WhatsApp from {cfg.home} (the service?).\n"
                 "Stop it first (`systemctl --user stop tinyagent`), or use `tinyagent chat`, "
                 "which works alongside it.")
    return handle


def _wa(args, login_only: bool):
    cfg = load_config()
    args.lock = _lock(cfg)
    from .whatsapp import WhatsApp
    wa = WhatsApp(cfg, Store(cfg.db_path), pair_phone=getattr(args, "phone", "") or "",
                  login_only=login_only)

    def on_term(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)
    return wa


def cmd_login(args) -> None:
    _wa(args, login_only=True).run()


def cmd_run(args) -> None:
    from .scheduler import Scheduler
    wa = _wa(args, login_only=False)
    scheduler = Scheduler(wa.app, ready=lambda: wa.connected)
    scheduler.start()
    try:
        wa.run()
    finally:
        scheduler.stop()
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
              owner_chats=lambda: [f"cli:{args.chat}"])

    def feed(text: str) -> None:
        app.handle(Incoming(chat_id=f"cli:{args.chat}", sender=args.name, text=text, is_owner=True,
                            is_self_chat=not args.guest, channel="a terminal chat"))

    if args.message:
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


def cmd_mcp(args) -> None:
    from .mcp_server import serve
    serve(load_config(), args.conv, args.actor)


def cmd_service(args) -> None:
    cfg = load_config()
    exe = shutil.which("tinyagent") or f"{sys.executable} -m tinyagent"
    unit = UNIT.format(exe=exe, home=cfg.home, path=os.environ.get("PATH", ""))
    target = Path.home() / ".config/systemd/user/tinyagent.service"
    if not args.install:
        print(unit)
        print(f"# `tinyagent service --install` writes this to {target}", file=sys.stderr)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(unit)
    print(f"Wrote {target}\nStart it with:\n"
          "  systemctl --user daemon-reload && systemctl --user enable --now tinyagent\n"
          "  sudo loginctl enable-linger $USER   # keep it running after logout\n"
          "Logs: journalctl --user-unit tinyagent -f")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="tinyagent", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("-v", "--verbose", action="store_true")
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
    p = sub.add_parser("service", help="print or install a systemd user unit")
    p.add_argument("--install", action="store_true")
    p.set_defaults(fn=cmd_service)
    p = sub.add_parser("mcp", help="(internal) MCP tool server spawned by the backend CLI")
    p.add_argument("--conv", type=int, required=True)
    p.add_argument("--actor", default="")
    p.set_defaults(fn=cmd_mcp)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.verbose:  # our own loggers only; whatsmeow at DEBUG is a firehose
        logging.getLogger("tinyagent").setLevel(logging.DEBUG)
    args.fn(args)


if __name__ == "__main__":
    main()
