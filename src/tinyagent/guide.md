# Installing tinyagent — a guide for the coding agent doing it

You (Claude Code, Codex, or a similar agent with a shell) are setting up **tinyagent** for the
person you are working with. tinyagent is a small personal assistant they talk to on WhatsApp.
It runs on this machine and answers through the `claude` or `codex` CLI that is already signed
in here — very likely the same CLI you are running in.

Work through the steps in order. Each has a check; do not go on until the check passes. Tell
the person in a sentence what you are doing as you go — they may not be technical.

## Rules

- **Stop for the human steps.** Signing in to an account, scanning or typing a WhatsApp code and
  entering a password are theirs. Say exactly what they should do, then wait.
- **Never handle secrets.** Do not ask them to paste a password or token into this chat, and do
  not print one. If a secret is needed, tell them which file or prompt to type it into.
- **Keep the safe defaults.** Do not change `sandbox`, `allowed_tools` or `network_access` in
  `config.toml` unless they ask for it and you have told them what it allows.
- **Do not overwrite existing data.** If `~/.tinyagent` already exists, this is an upgrade:
  keep its `config.toml` and databases.
- **If a step fails,** read the error, try the fix listed under the step, and if that does not
  work, stop and report what you ran and what it printed. Do not improvise around a failure.
- Only do what is in this guide. Email summaries and other extras are separate; mention them at
  the end, do not set them up.

## 0. Look at the machine

```bash
uname -sm; command -v tinyagent uv claude codex systemctl launchctl
```

- Linux and macOS are supported. On Windows, stop: tinyagent needs WSL or a Linux/Mac machine.
- If `tinyagent` is already there, skip to **Upgrade** at the end.

## 1. Install

tinyagent needs Python 3.11+, which `uv` provides without touching the system Python.

```bash
command -v uv || curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv tool install --python 3.12 tinyagent-bot
tinyagent --version
```

Check: a version number is printed. If `tinyagent` is not found, `~/.local/bin` is not on
`PATH`; run `uv tool update-shell` and use the full path `~/.local/bin/tinyagent` meanwhile.
If you may not download and run the uv installer, ask the person first, or use
`pipx install tinyagent-bot` with an existing Python 3.11+.

## 2. Create the data directory and check the model CLIs

```bash
tinyagent init
```

Check: the output lists `claude` and/or `codex` with a version, and `backend order:` names at
least one.

If it says `NONE`: ask which subscription they have. ChatGPT → `npm install -g @openai/codex`;
Claude → `npm install -g @anthropic-ai/claude-code`. Signing in is a human step: ask them to run
`codex login` or `claude` in a terminal and finish the sign-in, then run `tinyagent doctor`.

## 3. Prove the model answers

```bash
tinyagent chat -m "Reply with the single word: ready"
```

Check: a line containing `ready`. This takes up to a minute.

- `Not logged in` / authentication errors: the CLI needs signing in (human step, see 2).
- If you are Claude Code and the nested `claude` fails with a model or session error, your own
  environment variables are leaking into it. Retry with a clean environment:
  `env -i HOME="$HOME" PATH="$PATH" USER="$USER" tinyagent chat -m "Reply with the single word: ready"`

## 4. Link WhatsApp — a human step

tinyagent also works over **Telegram** and **WeChat**. Ask which app they want. If it is not
WhatsApp, skip this step: do step 5, then give them the address from `tinyagent web` — both are
set up on that page (Telegram: a bot token from @BotFather; WeChat: a code to scan), and
WhatsApp can be switched off there. Continue with step 6 using the app they chose.

Before starting, tell the person two things and let them decide:

- tinyagent joins their WhatsApp as a *linked device*, like WhatsApp Web. It then answers in
  their "Message yourself" chat and in chats they switch on, and nowhere else.
- It uses an unofficial client library. That is fine for light personal use but is not endorsed
  by WhatsApp, so there is some risk to the account. A separate number avoids that.

Then ask for the WhatsApp phone number with country code, digits only (for example
`15551234567`), and run:

```bash
tinyagent login --phone <number>
```

It prints an 8-character **pairing code** within a few seconds. Give the person the code and
these instructions: *WhatsApp → Settings → Linked devices → Link a device → "Link with phone
number instead" → type the code.* The command prints `Linked.` and exits when they are done.

- Run it so that you can read its output while it is still running (in the background, or with
  a generous timeout — allow three minutes).
- If it times out or the code is rejected, run it again for a fresh code.
- Without `--phone` it draws a QR code in the terminal instead. Use that only if the person can
  see your terminal directly.
- Alternative, if they would rather scan: skip this step, do step 5 first, then give them the
  address from `tinyagent web`. The page shows the QR code and refreshes it by itself.
- `already running … (the service?)` means tinyagent is already running here; it is linked.

Check: `Linked.` was printed.

## 5. Keep it running

**Linux with systemd** (`systemctl --user status` works):

```bash
tinyagent service --install
systemctl --user daemon-reload
systemctl --user enable --now tinyagent
loginctl enable-linger "$USER"
sleep 8; systemctl --user is-active tinyagent
journalctl --user-unit tinyagent -n 20 --no-pager
```

If `enable-linger` is refused, it needs `sudo loginctl enable-linger <user>` — ask the person to
run it. Without it the agent stops when they log out.

**macOS:**

```bash
tinyagent service --install
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.tinyagent.agent.plist
sleep 8; tail -n 20 ~/.tinyagent/tinyagent.log
```

**Neither** (a container, no service manager): tell the person tinyagent only works while
`tinyagent run` is running, start it in a way that survives your session if you can (`tmux`,
`nohup tinyagent run > ~/.tinyagent/tinyagent.log 2>&1 &`), and say that it will not come back
after a reboot.

Check: the log shows `WhatsApp connected as <number>`.

## 6. End-to-end test — with the person

Ask them to open the **Message yourself** chat in WhatsApp (their own name at the top of the
chat list) and send "hello". A reply starting with 🤖 should arrive within a minute.

```bash
tinyagent sessions
```

Check: a session with their number and at least 2 messages. If nothing arrives, look at the log
from step 5 for a line `message in …`; no such line means the message never reached this
device (wrong chat, or WhatsApp still syncing — wait a minute and try again).

## 7. Hand over

Tell the person, briefly and in their language:

- It is running, and how to talk to it: the *Message yourself* chat. `/help` lists commands.
- To use it in a group, they send `/enable` in that group once; it then answers messages
  containing `@ai` (or everything, after `/enable always`).
- It remembers things when asked ("remember that…") and can remind them ("remind me at 8…").
- Everything it stores is in `~/.tinyagent`. Copying that directory moves the agent.
- **The settings page**: run `tinyagent web` and give them the address it prints. There they
  can switch chats on and off, change permissions and set up email without a terminal. The
  address contains a private token; tell them to keep it to themselves. On a remote machine,
  `tinyagent web --listen tailscale` (then restart the service) serves it to their own
  Tailscale devices.
- If someone else in the household should have an agent of their own (their own WhatsApp or
  Telegram, nothing shared with this one): `tinyagent instance add <name>`, or the "Agents for
  other people" card on the settings page. Do not create one unless they ask.
- How to see what it is doing: the log command from step 5, and `tinyagent sessions`.
- By default the model can search the web and read files but not change anything on this
  machine. That is deliberate.
- Optional next step: email summaries into a family group —
  https://github.com/xjtuwxg/TinyAgent-bot/blob/main/docs/email.md

Finish with what you could not do or verify, if anything.

## Upgrade

```bash
uv tool upgrade tinyagent-bot && tinyagent --version
systemctl --user restart tinyagent 2>/dev/null || launchctl kickstart -k "gui/$(id -u)/com.tinyagent.agent"
tinyagent doctor
```

Check: the new version is printed and the log shows `WhatsApp connected`. No re-linking is
needed; the WhatsApp link and all data live in `~/.tinyagent`.
