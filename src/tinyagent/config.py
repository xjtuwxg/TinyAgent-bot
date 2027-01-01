"""Configuration: one TOML file inside the data directory.

Everything tinyagent owns lives under TINYAGENT_HOME (default ~/.tinyagent):
config.toml, tinyagent.db, whatsapp.db, workspace/, media/. Copy that one
directory to migrate to another machine.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_CONFIG = """\
# tinyagent configuration

# IANA timezone used for scheduled tasks and for telling the model the time.
timezone = "{timezone}"

# "auto" picks the first installed CLI of claude, codex. Or "claude" / "codex".
backend = "auto"
# If the chosen backend fails (quota, auth, timeout), try the other one.
fallback = true

# In groups (and chats enabled with plain /enable) the agent only answers
# messages containing this word. Everything else is still recorded as context.
trigger = "@ai"

# Prepended to every reply. Handy when the agent runs on your own number.
reply_prefix = "🤖 "

# Phone numbers (digits only, with country code) that are owners. Messages
# sent from the linked WhatsApp account itself are always treated as owner,
# so this is only needed when the agent has its own dedicated number.
owners = []

# How many recent messages of a conversation are replayed to the model.
history_messages = 40
# After this many hours of silence the next message starts a fresh context
# (like /new: memories and tasks are kept, old messages stay searchable). 0 = never.
auto_new_hours = 6
# Every so many hours, ask each model CLI a one-word question and tell the owner
# if one has stopped working (expired login, retired model). 0 = never.
health_hours = 24
# Seconds before a backend call is abandoned.
timeout = 300

[claude]
bin = "claude"
model = ""
# Built-in tools the model may use besides tinyagent's own memory/task tools.
allowed_tools = "WebSearch,WebFetch,Read"
extra_args = []

# Email: mailboxes and routing rules are set up on the settings page and kept
# in mail.json; see docs/email.md.
[mail]
enabled = false
# Seconds between checks of each mailbox.
interval = 120
# Default language of summaries, e.g. "Chinese". Empty = same as the email.
language = ""

# The settings page. Open it with the address `tinyagent web` prints.
[web]
enabled = true
port = 8787
# "127.0.0.1" (this machine only; reach it over ssh -L), or "tailscale" to also
# serve it to your own devices on your tailnet.
listen = "127.0.0.1"

# Channels. Easiest to set up from the settings page.
[whatsapp]
enabled = true

[telegram]
enabled = false
# The bot token from @BotFather. Or set TINYAGENT_TELEGRAM_TOKEN.
token = ""

# WeChat is linked by scanning a code on the settings page.
[wechat]
enabled = false

[codex]
bin = "codex"
model = ""
# read-only: read files and search the web, nothing else.
# workspace-write: may also write inside <home>/workspace.
# danger-full-access: no sandbox at all — anyone who can message the agent
#   can run any command on this machine.
sandbox = "read-only"
# With workspace-write: let shell commands (curl, pip, git clone) use the network.
network_access = false
# disabled | cached | indexed | live
web_search = "live"
extra_args = []
"""


def home_dir() -> Path:
    return Path(os.environ.get("TINYAGENT_HOME") or Path.home() / ".tinyagent").expanduser()


def system_timezone() -> str:
    tz = os.environ.get("TZ")
    if tz:
        return tz.lstrip(":")
    try:
        text = Path("/etc/timezone").read_text().strip()
        if text:
            return text
    except OSError:
        pass
    try:
        target = os.readlink("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return "UTC"


@dataclass
class CliConfig:
    bin: str
    model: str = ""
    extra_args: list[str] = field(default_factory=list)
    allowed_tools: str = "WebSearch,WebFetch,Read"
    sandbox: str = "read-only"
    network_access: bool = False
    web_search: str = "live"


@dataclass
class MailConfig:
    enabled: bool = False
    host: str = "imap.gmail.com"
    port: int = 993
    user: str = ""
    password: str = ""
    folder: str = "INBOX"
    interval: int = 120
    senders: list[str] = field(default_factory=list)
    reminders: bool = True
    language: str = ""


@dataclass
class WhatsAppConfig:
    enabled: bool = True


@dataclass
class TelegramConfig:
    enabled: bool = False
    token: str = ""
    owners: list[str] = field(default_factory=list)
    api: str = "https://api.telegram.org"


@dataclass
class WeChatConfig:
    enabled: bool = False
    api: str = "https://ilinkai.weixin.qq.com"


@dataclass
class VoiceConfig:
    enabled: bool = True      # only does anything once the `voice` extra is installed
    model: str = "small"      # faster-whisper model: tiny, base, small, medium
    language: str = ""        # e.g. "zh" or "en"; empty lets the model tell


@dataclass
class BriefConfig:
    enabled: bool = False
    time: str = "07:00"       # local time of day
    chat: str = ""            # chat id it is sent to
    items: bool = True        # the shared list: overdue, today, the week ahead
    reminders: bool = True    # reminders and jobs that fire today
    docs: bool = True         # kept documents about to run out
    mail: bool = True         # email summaries of the last day
    quiet: bool = True        # say nothing on a day with nothing to say
    language: str = ""
    extra: str = ""           # the owner's own standing request, e.g. "add today's weather in Chicago"


@dataclass
class WebConfig:
    enabled: bool = True
    port: int = 8787
    listen: str = "127.0.0.1"


@dataclass
class Config:
    home: Path
    timezone: str = "UTC"
    backend: str = "auto"
    fallback: bool = True
    trigger: str = "@ai"
    reply_prefix: str = "🤖 "
    owners: list[str] = field(default_factory=list)
    history_messages: int = 40
    health_hours: float = 24
    auto_new_hours: float = 6
    timeout: int = 300
    claude: CliConfig = field(default_factory=lambda: CliConfig(bin="claude"))
    codex: CliConfig = field(default_factory=lambda: CliConfig(bin="codex"))
    mail: MailConfig = field(default_factory=MailConfig)
    web: WebConfig = field(default_factory=WebConfig)
    voice: VoiceConfig = field(default_factory=VoiceConfig)
    brief: BriefConfig = field(default_factory=BriefConfig)
    whatsapp: WhatsAppConfig = field(default_factory=WhatsAppConfig)
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    wechat: WeChatConfig = field(default_factory=WeChatConfig)

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except Exception:
            return ZoneInfo("UTC")

    @property
    def db_path(self) -> Path:
        return self.home / "tinyagent.db"

    @property
    def wa_db_path(self) -> Path:
        return self.home / "whatsapp.db"

    @property
    def workspace(self) -> Path:
        return self.home / "workspace"

    @property
    def media_dir(self) -> Path:
        return self.home / "media"

    @property
    def docs_dir(self) -> Path:
        return self.home / "docs"

    @property
    def config_path(self) -> Path:
        return self.home / "config.toml"


def ensure_home(home: Path | None = None) -> Path:
    """Create the data directory and a default config if missing."""
    home = home or home_dir()
    for d in (home, home / "workspace", home / "media"):
        d.mkdir(parents=True, exist_ok=True)
    cfg = home / "config.toml"
    if not cfg.exists():
        cfg.write_text(DEFAULT_CONFIG.format(timezone=system_timezone()))
    return home


def load_config(home: Path | None = None) -> Config:
    home = ensure_home(home)
    data = tomllib.loads((home / "config.toml").read_text())
    cfg = Config(home=home, timezone=system_timezone())
    for key in ("timezone", "backend", "fallback", "trigger", "reply_prefix",
                "history_messages", "auto_new_hours", "health_hours", "timeout"):
        if key in data:
            setattr(cfg, key, data[key])
    cfg.owners = [digits(str(o)) for o in data.get("owners", [])]
    for name in ("claude", "codex", "mail", "web", "voice", "brief", "whatsapp", "telegram", "wechat"):
        section = data.get(name, {})
        cli = getattr(cfg, name)
        for key, value in section.items():
            if hasattr(cli, key):
                setattr(cli, key, value)
    # Settings changed from the web UI win over config.toml.
    try:
        apply_settings(cfg, read_settings(home))
    except ValueError:
        pass  # a hand-edited settings.json with a bad value must not stop the agent
    # Environment overrides, mostly for Docker.
    if os.environ.get("TINYAGENT_BACKEND"):
        cfg.backend = os.environ["TINYAGENT_BACKEND"]
    if os.environ.get("TINYAGENT_WEB_LISTEN"):
        cfg.web.listen = os.environ["TINYAGENT_WEB_LISTEN"]
    if os.environ.get("TINYAGENT_TELEGRAM_TOKEN"):
        cfg.telegram.token, cfg.telegram.enabled = os.environ["TINYAGENT_TELEGRAM_TOKEN"], True
    if os.environ.get("TINYAGENT_MAIL_PASSWORD"):
        cfg.mail.password = os.environ["TINYAGENT_MAIL_PASSWORD"]
    if os.environ.get("TINYAGENT_OWNERS"):
        cfg.owners = [digits(o) for o in os.environ["TINYAGENT_OWNERS"].split(",") if o.strip()]
    return cfg


# What the web UI may change, and the type each value must have. They are kept
# in settings.json next to config.toml (which stays a hand-written file with
# comments) and are applied on top of it.
EDITABLE: dict[str, type] = {
    "timezone": str, "backend": str, "fallback": bool, "trigger": str, "reply_prefix": str,
    "auto_new_hours": float, "history_messages": int, "health_hours": float,
    "codex.sandbox": str, "codex.network_access": bool, "codex.model": str,
    "claude.model": str, "claude.allowed_tools": str,
    "mail.enabled": bool, "mail.host": str, "mail.user": str, "mail.password": str,
    "mail.folder": str, "mail.language": str, "mail.senders": list, "mail.reminders": bool,
    "web.listen": str, "web.port": int,
    "whatsapp.enabled": bool,
    "telegram.enabled": bool, "telegram.token": str, "telegram.owners": list,
    "wechat.enabled": bool,
    "voice.enabled": bool, "voice.model": str, "voice.language": str,
    "brief.enabled": bool, "brief.time": str, "brief.chat": str, "brief.items": bool, "brief.reminders": bool,
    "brief.docs": bool, "brief.mail": bool, "brief.quiet": bool, "brief.language": str, "brief.extra": str,
}
# Never sent to the browser; an empty value from the page means "keep the saved one".
SECRETS = ("mail.password", "telegram.token")
CHOICES = {
    "backend": ("auto", "claude", "codex", "echo"),
    "codex.sandbox": ("read-only", "workspace-write", "danger-full-access"),
    "voice.model": ("tiny", "base", "small", "medium"),
}


def read_settings(home: Path) -> dict:
    try:
        data = json.loads((home / "settings.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def clean_settings(values: dict) -> dict:
    """Validate and coerce; raises ValueError naming the offending key."""
    out = {}
    for key, value in values.items():
        kind = EDITABLE.get(key)
        if kind is None:
            raise ValueError(f"{key} cannot be changed here")
        if kind is bool:
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
        elif kind is list:
            if not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
                raise ValueError(f"{key} must be a list of text")
            value = [v.strip() for v in value if v.strip()]
        elif kind in (int, float):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key} must be a number")
            value = kind(value)
            if value < 0:
                raise ValueError(f"{key} cannot be negative")
        else:
            if not isinstance(value, str):
                raise ValueError(f"{key} must be text")
            value = value.strip() if key != "reply_prefix" else value
        if key in CHOICES and value not in CHOICES[key]:
            raise ValueError(f"{key} must be one of: {', '.join(CHOICES[key])}")
        if key == "timezone":
            try:
                ZoneInfo(value)
            except Exception:
                raise ValueError(f"unknown timezone {value!r}") from None
        if key == "brief.time" and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError("brief.time must be a time of day like 07:00")
        if key == "brief.extra":
            value = value[:500]
        if key == "history_messages" and value < 2:
            raise ValueError("history_messages must be at least 2")
        out[key] = value
    return out


def apply_settings(cfg: Config, values: dict) -> None:
    for key, value in clean_settings(values).items():
        section, _, name = key.rpartition(".")
        setattr(getattr(cfg, section) if section else cfg, name, value)


def save_settings(cfg: Config, changes: dict) -> None:
    """Persist changes and apply them to the live config (no restart needed)."""
    changes = clean_settings(changes)
    merged = {**read_settings(cfg.home), **changes}
    path = cfg.home / "settings.json"
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)  # it can hold the mailbox password
    path.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n")
    apply_settings(cfg, changes)


def digits(text: str) -> str:
    return "".join(ch for ch in text if ch.isdigit())
