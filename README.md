<p align="center">
  <img src="https://raw.githubusercontent.com/xjtuwxg/TinyAgent-bot/main/docs/logo.svg" width="120" alt="tinyagent logo">
</p>

<h1 align="center">tinyagent</h1>

<p align="center">
  A tiny personal agent you talk to on WhatsApp, Telegram or WeChat,<br>
  running on your own box with your Claude / Codex subscription.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/license-MIT-2dd4bf" alt="MIT license">
  <img src="https://img.shields.io/badge/code-~4000%20lines-4f46e5" alt="about 4000 lines">
</p>

<p align="center"><a href="https://github.com/xjtuwxg/TinyAgent-bot/blob/main/docs/README.zh-CN.md">中文文档</a></p>

---

- 💬 **Chat from your phone** — WhatsApp, Telegram or WeChat; ask questions, search the web, send a picture
- 🧠 **Memory** — "remember I'm allergic to peanuts" sticks across conversations
- ⏰ **Scheduled tasks** — "weather every morning at 8", "remind me in 20 minutes"
- ☀️ **A daily briefing** — one message each morning: what is overdue, today and the week ahead on the list, today's reminders, documents running out, yesterday's email. You choose the time, the chat, what goes in, and can add a standing request ("and the weather")
- 🎤 **Voice messages** — speak instead of typing. Transcribed on your own machine (optional extra: `pip install "tinyagent-bot[voice]"`), nothing goes to a speech service
- 📎 **Files back to you** — "send me the policy PDF", "that photo again": it puts a kept document, a file you sent earlier or one it made into the chat. Only from its own folders, never anything else on the machine
- 📄 **A document library** — send a policy or contract as a PDF or photos and say "keep this" (or upload it on the settings page); later ask "does my plan cover glasses?" or "is this bill right?" and it answers from the document's own words. Open only in the chats you choose
- 🗓 **A shared list** — dated events and things to do, the same in every chat: "what is on this week?", "the form is handed in"; email summaries add to it, and the settings page shows it
- 👥 **Shared sessions** — two people, or a group, share one transcript, memory and task list
- 📧 **Email in** — watch your mailboxes and route mail to chats by rule: school emails one by one with reminders, local news as a daily digest ([setup](https://github.com/xjtuwxg/TinyAgent-bot/blob/main/docs/email.md))
- 🖥️ **A settings page** — link your messaging apps, pick chats, set permissions and email from your browser, over localhost, SSH or Tailscale
- 🔒 **No public IP** — every channel connects outbound, so the host can sit behind Tailscale or NAT
- 🔑 **No API keys** — drives the `claude` and `codex` CLIs with their own subscription login, and falls back from one to the other
- 📦 **One directory of state** — copy `~/.tinyagent` to move the agent to another machine

## Install with your agent

Already use Claude Code or Codex? Paste this into it and let it do the work:

```text
Install and set up tinyagent (the PyPI package tinyagent-bot) on this machine.
Run `uvx tinyagent-bot guide` (install uv first if it is missing) and follow the
guide it prints, step by step. Stop and tell me whenever something needs me:
signing in, a WhatsApp pairing code, or a password.
```

It installs the package, checks the model, links WhatsApp with a code you type on your phone,
and sets up the background service. The guide it follows is
[`src/tinyagent/guide.md`](https://github.com/xjtuwxg/TinyAgent-bot/blob/main/src/tinyagent/guide.md).

## Manual install

You need Python 3.11+ and at least one logged-in CLI (`claude` or `codex`).

```bash
uv tool install tinyagent-bot        # or: pipx install tinyagent-bot
tinyagent init                       # creates ~/.tinyagent and checks your setup
tinyagent login                      # scan the QR code with WhatsApp → Linked devices
tinyagent run
```

Then open the **Message yourself** chat in WhatsApp and say hello.

Prefer Telegram or WeChat, or a browser to a terminal? Skip `tinyagent login`: start
`tinyagent run`, open the page `tinyagent web` points to, and do the linking there.

Keep it running as a service:

```bash
tinyagent service --install
systemctl --user daemon-reload && systemctl --user enable --now tinyagent
```

Prefer a typed code to a QR? `tinyagent login --phone <number with country code>`.
No phone at hand? `tinyagent chat` talks to the same agent in your terminal.

## Channels

Switch on any of them, or several at once, from the settings page. They share the same
memory, reminders and commands, and `/share` + `/join` can even merge chats across channels.

| | How you link it | Groups | Good to know |
| --- | --- | --- | --- |
| **WhatsApp** | Scan a code as a linked device | Yes | Unofficial client library; see Safety |
| **Telegram** | Create a bot with @BotFather, paste its token, tap one link to claim it | Yes | Official Bot API. In groups a bot only sees messages that mention it, unless you turn off Group Privacy in @BotFather |
| **WeChat** *(experimental)* | Scan a code in WeChat | No | Not yet confirmed with a real account, and it appears to need a mainland-China Weixin account (overseas WeChat accounts are refused). Tencent's official bot service. The bot can only *answer*: about ten replies within a day of your last message, so reminders wait until you have written recently. Still being rolled out: if WeChat says your account does not support the feature, it is not open to you yet |

All three connect outbound, so none of them needs a public IP.

## The settings page

While tinyagent runs it serves a small web page where you link WhatsApp by scanning a code,
switch chats on and off, set what the model may do, configure email, and look at what it
remembers. No config file or chat command needed.

It opens on an overview that shows what is working and puts anything that needs you at the
top with a button to the page that fixes it; chats, email, channels, the model, and sessions
with their memories each have a page of their own. English and Chinese; works on a phone.

```bash
tinyagent web        # prints the address, with a private access token
```

It listens on the machine itself. For an agent on a remote box, either tunnel it
(`ssh -L 8787:127.0.0.1:8787 box`) or serve it to your own Tailscale devices:

```bash
tinyagent web --listen tailscale
```

Every request needs the token in that link: the page can read conversations and loosen
permissions, so treat the link like a password.

## One machine, several people

Sharing one agent is the simple way: put it in a family group, or let someone write to your
Telegram bot and switch them on. When someone should have **their own** — their own WhatsApp
or Telegram, conversations, memories and settings — add a separate agent:

```bash
tinyagent instance add ann      # or "Add an agent" on the settings page
```

It starts a second service with its own data directory (`~/.tinyagent-ann`) and settings page,
and prints the link to that page. Only the machine's model subscription is shared.
`tinyagent instance list` shows them; `tinyagent -i ann <command>` works with one.

## Docker

```bash
docker compose build
mkdir -p state && cp -r ~/.codex state/.codex      # bring your Codex login
docker compose run --rm tinyagent login
docker compose up -d
```

For Claude, put `CLAUDE_CODE_OAUTH_TOKEN=<output of claude setup-token>` in `.env`.
Everything stateful lives in `./state`.

The settings page is published on the host's own `127.0.0.1:8787`; get its link with
`docker compose exec tinyagent tinyagent web`. Separate agents (`tinyagent instance add`) are
not available inside one container — run a second container with its own `state` directory.

## Using it

Just talk. Memory and reminders work in plain language; commands are there when you want them.

| Command | What it does |
| --- | --- |
| `/help` `/status` | Help and current state |
| `/backend claude\|codex\|auto` | Switch the model for this session |
| `/memories` `/forget <id>` | List or delete memories |
| `/tasks` `/cancel <id>` | List or cancel scheduled tasks |
| `/new` | Fresh context; memories and tasks are kept |
| `/topic <name>` `/topic off` `/topics` | Named topics, each with its own context |
| `/share` `/join <code>` `/leave` | Share one session between two chats |
| `/enable [always]` `/disable` `/allow <id>` `/chats` | Owner only: where the agent works |
| `/docs [on\|off]` | Owner only: whether the document library may be used in this chat |

**Sharing with someone else.** Either create a group and send `/enable` in it — every message is
recorded, and messages containing `@ai` get an answer — or have each person chat privately and
link the two chats with `/share` and `/join`.

If two people in a WhatsApp chat each run their own agent, each agent answers only its own
person: once it has seen the other agent speak there, it leaves that person's messages to it.

**Several subjects in one chat.** `/topic kvcache` opens a topic with its own context; `/topic off`
returns to the main chat. When you leave a topic it is summarised, and when you come back the
summary and its recent messages are loaded again, so yesterday's thread picks up where it stopped.
Memories and scheduled tasks are shared across topics.

**Looking inside.** On the host, `tinyagent sessions` lists every session and the chats in it;
`tinyagent show <id>` prints its memories, tasks and recent messages. After 6 hours of silence
the next message starts a fresh context on its own (`auto_new_hours` in `config.toml`).

## How it works

```
WhatsApp ─┐                                    ┌─ settings page (localhost / SSH / Tailscale)
Telegram ─┼─(their servers)─▶  tinyagent  ◀────┤
WeChat   ─┘   outbound only        │           └─ mailbox (IMAP)
                                   │  SQLite: transcript, memories, tasks
                                   ├─▶ claude -p …      one CLI call per reply
                                   └─▶ codex exec …     tools write back over MCP
```

Each reply is one stateless CLI call. tinyagent keeps the transcript itself and replays the
recent part, with memories and tasks, in the prompt — which is why a session can switch
backend at any time.

## Safety

- The agent only works in chats you enabled: your own *Message yourself* chat, chats where you
  sent `/enable`, and people you `/allow`. Everything else is neither answered nor recorded.
- Models get little power by default: Claude can search the web, fetch pages and read files;
  Codex runs in a read-only sandbox. Loosen this in `config.toml` — and remember that people
  in a shared chat can drive the agent too.
- Kept documents sit unencrypted in `~/.tinyagent/docs`, and what a question needs from them is
  sent to the model like any other message. The library is open in your own private chat only,
  until you open it elsewhere (`/docs on`, or the Documents page) — then everyone in that chat
  can ask about the documents. This switch governs the agent's own document tools; it is not a
  wall. Codex can read any file the account can, in every sandbox mode, so with Codex someone in
  another enabled chat could still have it open those files. Enable the agent only for people
  you would trust with them.
- The WhatsApp side uses [neonize](https://github.com/krypton-byte/neonize), an unofficial
  client for the WhatsApp Web protocol. It is fine for light personal use but not endorsed by
  WhatsApp, so there is some risk to the account. Give the agent its own number if that worries you.

## Development

```bash
uv venv && uv pip install -e '.[dev]' && .venv/bin/pytest
```

MIT licensed.
