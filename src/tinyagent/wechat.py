"""WeChat channel, through Tencent's iLink bot service (the "ClawBot" plugin).

This is the official way to connect a personal WeChat account to an agent:
the person scans a QR code in WeChat, and messages are then fetched by long
polling — outbound only, like the other channels. What the service allows
shapes what tinyagent can do here:

* one-to-one only: the bot talks with the person who linked it, no groups;
* the bot can only answer: each incoming message carries a context token,
  good for about a day and about ten replies. Reminders therefore wait until
  the person has written recently enough;
* text only for now (voice notes arrive as their transcript).

The wire format follows Tencent's openclaw-weixin plugin (protocol doc in
github.com/Tencent/openclaw-weixin). It is a young service that Tencent can
change or withdraw.
"""

from __future__ import annotations

import base64
import json
import logging
import random
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__
from .channels import remember_seen, seen_chats
from .config import Config
from .core import App, Incoming
from .store import Store

log = logging.getLogger("tinyagent.wechat")

PLUGIN_VERSION = "2.4.10"   # the official client version whose protocol this speaks
CLIENT_VERSION = str((2 << 16) | (4 << 8) | 10)
SESSION_EXPIRED = -14
CONTEXT_SECONDS = 23 * 3600  # a context token is good for about a day; stay inside it
CONTEXT_REPLIES = 10         # and for about ten messages
LOGIN_SECONDS = 480


class WeChatError(Exception):
    pass


class WeChat:
    def __init__(self, cfg: Config, store: Store, app: App):
        self.cfg, self.store, self.app = cfg, store, app
        self.connected = False
        self.error = ""
        self.account: dict = self._load("wx:account") or {}
        self.login: dict = {}          # {"status", "qr", "url"} while a login is in progress
        self._verify_code = ""
        self._stop = threading.Event()
        self._typing: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    # --- small helpers -----------------------------------------------------------
    def _load(self, key: str):
        try:
            return json.loads(self.store.kv_get(key) or "null")
        except json.JSONDecodeError:
            return None

    def _save(self, key: str, value) -> None:
        self.store.kv_set(key, json.dumps(value, ensure_ascii=False))

    @property
    def base_info(self) -> dict:
        return {"channel_version": PLUGIN_VERSION, "bot_agent": f"tinyagent/{__version__}"}

    def _request(self, base: str, path: str, body: dict | None = None, token: str = "",
                 timeout: float = 15) -> dict:
        headers = {
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": base64.b64encode(str(random.getrandbits(32)).encode()).decode(),
            "iLink-App-Id": "bot",
            "iLink-App-ClientVersion": CLIENT_VERSION,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base.rstrip("/") + path, data=data, headers=headers,
                                     method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                raw = res.read()
        except urllib.error.HTTPError as exc:
            raise WeChatError(f"HTTP {exc.code}") from None
        except TimeoutError:
            raise
        except OSError as exc:
            if "timed out" in str(exc):
                raise TimeoutError from None
            raise WeChatError(str(exc)) from None
        try:
            return json.loads(raw) if raw.strip() else {}
        except ValueError:
            raise WeChatError("unexpected reply from the WeChat service") from None

    def _api(self, path: str, body: dict, timeout: float = 15) -> dict:
        """An authenticated call; raises WeChatError on any error code."""
        reply = self._request(self.account.get("base") or self.cfg.wechat.api, path,
                              {**body, "base_info": self.base_info}, self.account.get("token", ""), timeout)
        code = reply.get("errcode") or reply.get("ret") or 0
        if code == SESSION_EXPIRED:
            self._expired()
            raise WeChatError("the WeChat link expired — scan the code again")
        if code:
            raise WeChatError(f"{reply.get('errmsg') or 'request refused'} ({code})")
        return reply

    def _expired(self) -> None:
        if self.account:
            log.error("WeChat session expired; it has to be linked again from the settings page")
        self.account = {}
        self.store.kv_delete("wx:account")
        self.connected = False
        self.error = "The link expired. Scan the code again."

    # --- lifecycle -----------------------------------------------------------------
    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.loop, name="wechat", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()

    def loop(self) -> None:
        timeout, fails = 35.0, 0
        while not self._stop.is_set():
            if not (self.cfg.wechat.enabled and self.account.get("token")):
                self.connected = False
                self._stop.wait(2)
                continue
            try:
                reply = self._api("/ilink/bot/getupdates",
                                  {"get_updates_buf": self.store.kv_get("wx:cursor") or ""}, timeout + 8)
            except TimeoutError:
                self.connected = True   # an empty long poll is the normal quiet case
                continue
            except WeChatError as exc:
                self.connected = False
                if self.account:        # not the expiry case, which already explained itself
                    self.error = str(exc)
                    fails += 1
                    log.warning("WeChat: %s", exc)
                self._stop.wait(30 if fails >= 3 else 2)
                continue
            if not self.connected:
                log.info("WeChat connected")
            self.connected, self.error, fails = True, "", 0
            if reply.get("longpolling_timeout_ms"):
                timeout = min(max(reply["longpolling_timeout_ms"] / 1000, 5), 120)
            for message in reply.get("msgs") or []:
                try:
                    self.handle(message)
                except Exception:
                    log.exception("failed to handle a WeChat message")
            if reply.get("get_updates_buf"):
                self.store.kv_set("wx:cursor", reply["get_updates_buf"])

    # --- linking ---------------------------------------------------------------------
    def start_login(self) -> None:
        """Begin (or restart) the QR login; progress shows up in `state()`."""
        with self._lock:
            if self.login.get("status") in ("wait", "scaned", "need_verifycode"):
                return
            self.login = {"status": "starting", "qr": "", "url": ""}
        threading.Thread(target=self._login, name="wechat-login", daemon=True).start()

    def submit_code(self, code: str) -> None:
        self._verify_code = "".join(ch for ch in code if ch.isdigit())

    def _new_qr(self) -> str:
        reply = self._request(self.cfg.wechat.api, "/ilink/bot/get_bot_qrcode?bot_type=3",
                              {"local_token_list": []})
        key, url = reply.get("qrcode"), reply.get("qrcode_img_content")
        if not (key and url):
            raise WeChatError(reply.get("errmsg") or "the WeChat service returned no code")
        import segno  # ships with the WhatsApp library; the service gives a link to draw, not an image
        self.login = {"status": "wait", "url": url,
                      "qr": segno.make_qr(url).svg_inline(scale=5, border=2, omitsize=True)}
        return key

    def _login(self) -> None:
        host, refreshes, deadline = self.cfg.wechat.api, 0, time.time() + LOGIN_SECONDS
        self._verify_code = ""
        try:
            key = self._new_qr()
            while time.time() < deadline and not self._stop.is_set():
                path = "/ilink/bot/get_qrcode_status?qrcode=" + urllib.parse.quote(key)
                if self._verify_code:
                    path += "&verify_code=" + urllib.parse.quote(self._verify_code)
                try:
                    reply = self._request(host, path, timeout=40)
                except (TimeoutError, WeChatError):
                    time.sleep(1)
                    continue
                status = reply.get("status", "")
                if status == "confirmed":
                    if not (reply.get("bot_token") and reply.get("ilink_bot_id")):
                        raise WeChatError("the WeChat service confirmed without credentials")
                    self.account = {"token": reply["bot_token"], "base": reply.get("baseurl") or self.cfg.wechat.api,
                                    "bot_id": reply["ilink_bot_id"], "owner": reply.get("ilink_user_id", "")}
                    self._save("wx:account", self.account)
                    self.store.kv_delete("wx:cursor")
                    self.login, self.error = {}, ""
                    log.info("WeChat linked as %s", self.account["bot_id"])
                    return
                if status == "scaned":
                    self._verify_code = ""
                    self.login["status"] = "scaned"
                elif status == "scaned_but_redirect" and reply.get("redirect_host"):
                    host = "https://" + reply["redirect_host"]
                elif "need_verifycode" in status:
                    self._verify_code = ""
                    self.login["status"] = "need_verifycode"
                elif status in ("expired", "verify_code_blocked"):
                    refreshes += 1
                    if refreshes > 3:
                        raise WeChatError("the code expired; start again")
                    key, host = self._new_qr(), self.cfg.wechat.api
                time.sleep(1)
            raise WeChatError("nobody scanned the code in time; start again")
        except Exception as exc:
            log.warning("WeChat login: %s", exc)
            self.login = {"status": "failed", "qr": "", "url": "", "error": str(exc)}

    def unlink(self) -> None:
        self.account, self.login, self.connected, self.error = {}, {}, False, ""
        self.store.kv_delete("wx:account")
        self.store.kv_delete("wx:cursor")

    def state(self) -> dict:
        login = self.login
        return {"enabled": self.cfg.wechat.enabled, "linked": bool(self.account.get("token")),
                "connected": self.connected, "error": self.error or login.get("error", ""),
                "login": login.get("status", ""), "qr": login.get("qr", ""), "url": login.get("url", "")}

    def known_chats(self) -> list[dict]:
        chats = seen_chats(self.store, "wx:")
        owner = self.account.get("owner")
        if owner and not any(c["chat_id"] == f"wx:{owner}" for c in chats):
            chats.insert(0, {"chat_id": f"wx:{owner}", "name": "Your WeChat chat with the agent", "kind": "self"})
        return chats

    # --- context tokens ----------------------------------------------------------------
    def _context(self, user: str) -> dict | None:
        ctx = self._load(f"wx:ctx:{user}")
        if not ctx or time.time() - ctx.get("ts", 0) > CONTEXT_SECONDS or ctx.get("sent", 0) >= CONTEXT_REPLIES:
            return None
        return ctx

    def can_send(self, chat_id: str) -> bool:
        """WeChat only lets the bot answer: is there a fresh context for this person?"""
        return self.connected and self._context(chat_id[3:]) is not None

    # --- outgoing ------------------------------------------------------------------------
    def send(self, chat_id: str, text: str) -> None:
        user = chat_id[3:]
        ctx = self._context(user)
        if ctx is None:
            raise RuntimeError("WeChat only delivers replies: this person has to write first "
                               "(again after a day, or after ten of my messages)")
        self._api("/ilink/bot/sendmessage", {"msg": {
            "from_user_id": "", "to_user_id": user,
            "client_id": f"tinyagent:{int(time.time() * 1000)}-{secrets.token_hex(4)}",
            "message_type": 2, "message_state": 2, "context_token": ctx["token"],
            "item_list": [{"type": 1, "text_item": {"text": text}}]}})
        ctx["sent"] = ctx.get("sent", 0) + 1
        self._save(f"wx:ctx:{user}", ctx)

    def typing(self, chat_id: str, on: bool) -> None:
        user = chat_id[3:]
        previous = self._typing.pop(chat_id, None)
        if previous:
            previous.set()
        ctx = self._context(user)
        if not on or ctx is None:
            return
        done = self._typing[chat_id] = threading.Event()

        def keep():
            try:
                ticket = self._api("/ilink/bot/getconfig", {"ilink_user_id": user,
                                                            "context_token": ctx["token"]}, 10).get("typing_ticket")
                if not ticket:
                    return
                while not done.is_set():
                    self._api("/ilink/bot/sendtyping", {"ilink_user_id": user, "typing_ticket": ticket,
                                                        "status": 1}, 10)
                    done.wait(5)
                self._api("/ilink/bot/sendtyping", {"ilink_user_id": user, "typing_ticket": ticket,
                                                    "status": 2}, 10)
            except (WeChatError, TimeoutError):
                pass
        threading.Thread(target=keep, daemon=True).start()

    def owner_chats(self) -> list[str]:
        owner = self.account.get("owner")
        return [f"wx:{owner}"] if owner else []

    # --- incoming ------------------------------------------------------------------------
    def handle(self, message: dict) -> None:
        if message.get("message_type") != 1:   # 1 = written by a person; 2 = our own
            return
        user = message.get("from_user_id") or ""
        if not user:
            return
        if message.get("context_token"):
            self._save(f"wx:ctx:{user}", {"token": message["context_token"], "ts": time.time(), "sent": 0})

        text = ""
        for item in message.get("item_list") or []:
            kind = item.get("type")
            if kind == 1:
                text = (item.get("text_item") or {}).get("text", "")
            elif kind == 3:
                text = (item.get("voice_item") or {}).get("text", "") or "[voice message]"
            elif kind in (2, 4, 5):
                text = {2: "[image]", 4: "[file]", 5: "[video]"}[kind]
            if text:
                break
        text = text.strip()
        if not text:
            return

        chat_id = f"wx:{user}"
        is_owner = bool(user) and user == self.account.get("owner")
        name = "Me" if is_owner else user.split("@")[0][:8]
        known = self.store.chat(chat_id)
        if known is None and not is_owner:
            remember_seen(self.store, chat_id, f"WeChat {name}", "person")
        log.info("message in %s (owner=%s enabled=%s, %d chars)", chat_id, is_owner,
                 bool(known and known["enabled"]) or is_owner, len(text))
        self.app.handle(Incoming(
            chat_id=chat_id, sender=name, text=text, is_owner=is_owner, channel="WeChat",
            chat_name="WeChat" if is_owner else f"WeChat {name}",
        ))
