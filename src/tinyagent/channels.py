"""Several messaging channels behind one agent.

A chat id says which channel it belongs to: `tg:…` is Telegram, `wx:…` is
WeChat, `cli:…` the terminal, and anything else (WhatsApp's own `…@g.us` /
`…@s.whatsapp.net` ids) is WhatsApp. The router sends each reply back through
the channel its chat came from, so one conversation can even span channels
after /share and /join.
"""

from __future__ import annotations

import json
import logging

from .store import Store

log = logging.getLogger("tinyagent.channels")

PREFIXES = {"tg:": "telegram", "wx:": "wechat", "cli:": "cli"}
LABELS = {"whatsapp": "WhatsApp", "telegram": "Telegram", "wechat": "WeChat", "cli": "a terminal chat"}


def channel_of(chat_id: str) -> str:
    for prefix, name in PREFIXES.items():
        if chat_id.startswith(prefix):
            return name
    return "whatsapp"


def label_of(chat_id: str) -> str:
    return LABELS[channel_of(chat_id)]


class Router:
    def __init__(self):
        self.channels: dict[str, object] = {}

    def add(self, name: str, channel) -> None:
        self.channels[name] = channel

    def get(self, chat_id: str):
        return self.channels.get(channel_of(chat_id))

    def send(self, chat_id: str, text: str) -> None:
        channel = self.get(chat_id)
        if channel is None:
            raise RuntimeError(f"no channel is running for {chat_id}")
        channel.send(chat_id, text)

    def send_file(self, chat_id: str, path: str, name: str, caption: str = "") -> None:
        channel = self.get(chat_id)
        if channel is None:
            raise RuntimeError(f"no channel is running for {chat_id}")
        if not hasattr(channel, "send_file"):
            raise RuntimeError(f"{label_of(chat_id)} can not carry files here")
        channel.send_file(chat_id, path, name, caption)

    def typing(self, chat_id: str, on: bool) -> None:
        channel = self.get(chat_id)
        if channel is not None:
            try:
                channel.typing(chat_id, on)
            except Exception:
                pass  # a typing indicator is never worth failing a reply for

    def connected(self, chat_id: str) -> bool:
        channel = self.get(chat_id)
        if channel is None or not channel.connected:
            return False
        # Some channels can only answer (WeChat): online is not the same as reachable.
        can_send = getattr(channel, "can_send", None)
        return bool(can_send(chat_id)) if can_send else True

    def owner_chats(self) -> list[str]:
        chats: list[str] = []
        for channel in self.channels.values():
            if channel.connected:
                chats += channel.owner_chats()
        return chats


# --- chats that wrote to the agent but are not switched on -------------------
# Only who they are is kept (a name and a kind), never what they said, so the
# settings page can offer them to be switched on.

def remember_seen(store: Store, chat_id: str, name: str, kind: str) -> None:
    key = f"seen:{chat_id}"
    value = json.dumps({"name": name[:80], "kind": kind}, ensure_ascii=False)
    if store.kv_get(key) != value:
        store.kv_set(key, value)


def seen_chats(store: Store, prefix: str) -> list[dict]:
    out = []
    for key, value in store.kv_prefix(f"seen:{prefix}"):
        try:
            data = json.loads(value)
        except json.JSONDecodeError:
            continue
        out.append({"chat_id": key[5:], "name": data.get("name") or key[5:], "kind": data.get("kind", "person")})
    return out
