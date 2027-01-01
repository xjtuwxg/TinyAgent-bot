"""Telegram channel: an ordinary bot, driven through the official Bot API.

Messages are fetched by long polling, so like every other channel this is an
outbound connection only. The person creates a bot with @BotFather, pastes its
token into the settings page, and claims the bot by sending it `/start <code>`
— a Telegram bot can be written to by anyone, so nobody is an owner until then.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import secrets
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .channels import remember_seen, seen_chats
from .config import Config, save_settings
from .core import App, Incoming
from .docs import receive
from .store import Store
from .voice import hear

log = logging.getLogger("tinyagent.telegram")

POLL_SECONDS = 50
TG_MAX_BYTES = 20 * 1024 * 1024   # the Bot API's own limit on downloads


class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, cfg: Config, store: Store, app: App):
        self.cfg, self.store, self.app = cfg, store, app
        self.connected = False
        self.error = ""
        self.username = ""
        self.bot_id = 0
        self._token = ""           # the token the current identity belongs to
        self._stop = threading.Event()
        self._typing: dict[str, threading.Event] = {}

    # --- API -------------------------------------------------------------------
    def call(self, method: str, _timeout: float = 20, **params):
        token = self.cfg.telegram.token
        req = urllib.request.Request(
            f"{self.cfg.telegram.api}/bot{token}/{method}",
            data=json.dumps(params).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=_timeout) as res:
                data = json.loads(res.read())
        except urllib.error.HTTPError as exc:
            try:
                data = json.loads(exc.read())
            except (ValueError, OSError):
                raise TelegramError(f"HTTP {exc.code}") from None
        except (OSError, ValueError) as exc:
            raise TelegramError(str(exc)) from None
        if not data.get("ok"):
            raise TelegramError(data.get("description") or "request failed")
        return data.get("result")

    # --- lifecycle ---------------------------------------------------------------
    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.loop, name="telegram", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()

    def loop(self) -> None:
        while not self._stop.is_set():
            t = self.cfg.telegram
            if not (t.enabled and t.token):
                self.connected, self._token = False, ""
                self._stop.wait(2)
                continue
            try:
                if t.token != self._token:   # first run, or the token was changed in the UI
                    me = self.call("getMe")
                    self.bot_id, self.username, self._token = me["id"], me.get("username", ""), t.token
                    log.info("Telegram connected as @%s", self.username)
                self.connected, self.error = True, ""
                offset = int(self.store.kv_get(f"tg:offset:{self.bot_id}") or 0)
                updates = self.call("getUpdates", _timeout=POLL_SECONDS + 10, offset=offset,
                                    timeout=POLL_SECONDS, allowed_updates=["message"])
            except TelegramError as exc:
                if self.error != str(exc):
                    log.warning("Telegram: %s", exc)
                self.connected, self.error, self._token = False, str(exc), ""
                self._stop.wait(10)
                continue
            for update in updates:
                self.store.kv_set(f"tg:offset:{self.bot_id}", str(update["update_id"] + 1))
                message = update.get("message")
                if message:
                    try:
                        self.handle(message)
                    except Exception:
                        log.exception("failed to handle a Telegram message")

    # --- claiming the bot ----------------------------------------------------------
    def pair_code(self) -> str:
        """The code an owner sends as `/start <code>`; stable until it is used."""
        code = self.store.kv_get("tg:paircode")
        if not code:
            code = secrets.token_hex(3).upper()
            self.store.kv_set("tg:paircode", code)
        return code

    def state(self) -> dict:
        t = self.cfg.telegram
        return {"enabled": t.enabled, "has_token": bool(t.token), "connected": self.connected,
                "username": self.username, "error": self.error, "owners": len(t.owners),
                "pair_code": self.pair_code() if t.token else ""}

    def known_chats(self) -> list[dict]:
        return seen_chats(self.store, "tg:")

    # --- outgoing --------------------------------------------------------------------
    def send(self, chat_id: str, text: str) -> None:
        self.call("sendMessage", chat_id=int(chat_id[3:]), text=text,
                  link_preview_options={"is_disabled": True})

    def send_file(self, chat_id: str, path: str, name: str, caption: str = "") -> None:
        data = Path(path).read_bytes()
        # Telegram shows pictures inline up to 10 MB; anything else goes as a document.
        picture = name.lower().endswith((".jpg", ".jpeg", ".png", ".webp")) and len(data) <= 10 * 1024 * 1024
        method, field = ("sendPhoto", "photo") if picture else ("sendDocument", "document")
        boundary = "tinyagent" + secrets.token_hex(12)
        safe = name.replace('"', "'").replace("\r", " ").replace("\n", " ")
        parts = [("chat_id", str(int(chat_id[3:])))] + ([("caption", caption[:1000])] if caption else [])
        body = b"".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
                        for key, value in parts)
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{safe}"\r\n'
                 f"Content-Type: {mimetypes.guess_type(name)[0] or 'application/octet-stream'}\r\n\r\n").encode()
        body += data + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"{self.cfg.telegram.api}/bot{self.cfg.telegram.token}/{method}", data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=120) as res:
                answer = json.loads(res.read())
        except urllib.error.HTTPError as exc:
            try:
                answer = json.loads(exc.read())
            except (ValueError, OSError):
                raise TelegramError(f"HTTP {exc.code}") from None
        except (OSError, ValueError) as exc:
            raise TelegramError(str(exc)) from None
        if not answer.get("ok"):
            raise TelegramError(answer.get("description") or "the file was refused")

    def typing(self, chat_id: str, on: bool) -> None:
        # Telegram shows "typing…" for five seconds per call, so keep it alive.
        previous = self._typing.pop(chat_id, None)
        if previous:
            previous.set()
        if not on:
            return
        done = self._typing[chat_id] = threading.Event()

        def keep():
            while not done.is_set():
                try:
                    self.call("sendChatAction", chat_id=int(chat_id[3:]), action="typing", _timeout=10)
                except TelegramError:
                    return
                done.wait(4)
        threading.Thread(target=keep, daemon=True).start()

    def owner_chats(self) -> list[str]:
        return [f"tg:{owner}" for owner in self.cfg.telegram.owners]

    # --- incoming --------------------------------------------------------------------
    def handle(self, message: dict) -> None:
        chat, sender = message.get("chat") or {}, message.get("from") or {}
        if sender.get("is_bot") or "id" not in chat:
            return
        chat_id = f"tg:{chat['id']}"
        is_group = chat.get("type") in ("group", "supergroup")
        name = " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])) \
            or sender.get("username") or str(sender.get("id", "?"))
        chat_name = chat.get("title") or name
        text = (message.get("text") or message.get("caption") or "").strip()

        mention = f"@{self.username}".lower() if self.username else ""
        if text.startswith("/"):
            # "/help@my_bot arg" → "/help arg"
            head, sep, rest = text.partition(" ")
            command, _, to = head.partition("@")
            if to and to.lower() != self.username.lower():
                return  # a command for another bot in the group
            text = command + sep + rest
        reply_to = (message.get("reply_to_message") or {}).get("from") or {}
        addressed = bool(mention and mention in text.lower()) or reply_to.get("id") == self.bot_id

        sender_id = str(sender.get("id", ""))
        if text.startswith("/start ") and text.split()[1].upper() == self.pair_code() and not is_group:
            if sender_id not in self.cfg.telegram.owners:
                save_settings(self.cfg, {"telegram.owners": self.cfg.telegram.owners + [sender_id]})
            self.store.kv_delete("tg:paircode")
            self.store.enable_chat(chat_id, "always", chat_name)
            self.store.kv_delete(f"seen:{chat_id}")
            log.info("Telegram user %s claimed the bot", sender_id)
            self.app.send(chat_id, "Linked. I'm your assistant now — just talk to me. /help lists commands.")
            return

        if not self.cfg.telegram.owners and not is_group and text.split()[0:1] == ["/start"]:
            # Nobody owns the bot yet and someone pressed Start without the code:
            # say what is missing rather than leave a new user facing silence.
            self.app.send(chat_id, "Almost there. To make this bot yours, open tinyagent's settings page and "
                                   "tap “Open the bot in Telegram” in the Telegram card — or send me "
                                   "/start followed by the code shown there.")
            return

        known = self.store.chat(chat_id)
        if known is None:
            remember_seen(self.store, chat_id, chat_name, "group" if is_group else "person")

        images = []
        if known and known["enabled"] and message.get("photo"):
            try:
                images.append(self.download(message["photo"][-1]["file_id"]))
            except Exception as exc:
                log.warning("could not fetch a Telegram photo: %s", exc)
        files = []
        document = message.get("document")
        if known and known["enabled"] and document:
            fname = document.get("file_name") or "document"
            try:
                if document.get("file_size", 0) > TG_MAX_BYTES:
                    raise ValueError("Telegram lets a bot fetch files of at most 20 MB")
                files.append(self.download_file(document["file_id"], fname))
            except Exception as exc:
                log.warning("could not fetch the Telegram document %r: %s", fname, exc)
                text = (text + "\n" if text else "") + f"[a file, {fname}, could not be received: {exc}]"
        spoken = message.get("voice") or message.get("audio")
        # Speech is only worth the work where it will be answered.
        if (known and known["enabled"] and spoken and self.cfg.voice.enabled
                and (known["mode"] == "always" or addressed)):
            try:
                if spoken.get("file_size", 0) > TG_MAX_BYTES:
                    raise ValueError("the recording is too large")
                said = hear(self.cfg, self.fetch(spoken["file_id"])[0],
                            f"tg-{spoken.get('file_unique_id', int(time.time()))}", spoken.get("duration", 0))
            except Exception as exc:
                log.warning("could not fetch a Telegram voice message: %s", exc)
                said = f"[a voice message that could not be listened to: {exc}]"
            text = (text + "\n" if text else "") + said
        if not text and not images and not files:
            return
        log.info("message in %s from %s (enabled=%s, %d chars)", chat_id, name,
                 bool(known and known["enabled"]), len(text))
        self.app.handle(Incoming(
            chat_id=chat_id, sender=name, text=text, is_owner=sender_id in self.cfg.telegram.owners,
            is_group=is_group, channel="Telegram", chat_name=chat_name, images=images, files=files,
            addressed=addressed,
        ))

    def fetch(self, file_id: str) -> tuple[bytes, dict]:
        info = self.call("getFile", file_id=file_id)
        url = f"{self.cfg.telegram.api}/file/bot{self.cfg.telegram.token}/{info['file_path']}"
        with urllib.request.urlopen(url, timeout=60) as res:
            return res.read(), info

    def download_file(self, file_id: str, name: str) -> str:
        data, info = self.fetch(file_id)
        return receive(self.cfg, data, name, f"tg-{info.get('file_unique_id', int(time.time()))}")

    def download(self, file_id: str) -> str:
        info = self.call("getFile", file_id=file_id)
        url = f"{self.cfg.telegram.api}/file/bot{self.cfg.telegram.token}/{info['file_path']}"
        path = self.cfg.media_dir / f"tg-{info.get('file_unique_id', int(time.time()))}.jpg"
        with urllib.request.urlopen(url, timeout=30) as res:
            path.write_bytes(res.read())
        return str(path)
