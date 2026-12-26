"""WhatsApp channel: tinyagent joins your account as a linked device.

Uses neonize (whatsmeow) — the same protocol as WhatsApp Web. The connection
is outbound only, so the host needs no public IP, open port or webhook; a
machine that can reach the internet from behind Tailscale/NAT is enough.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .config import Config, digits
from .core import App, Incoming
from .store import Store

log = logging.getLogger("tinyagent.whatsapp")

STALE_SECONDS = 600
USER_SERVER = "s.whatsapp.net"


class WhatsApp:
    def __init__(self, cfg: Config, store: Store, pair_phone: str = "", login_only: bool = False):
        from neonize.client import NewClient
        from neonize.events import (ConnectedEv, LoggedOutEv, MessageEv, PairStatusEv,
                                    StreamReplacedEv)

        self.cfg, self.store = cfg, store
        self.pair_phone, self.login_only = digits(pair_phone), login_only
        self.connected = False
        self.failed = False  # ended in a way the service manager should retry
        self.me_pn = self.me_lid = self.me_name = ""
        self._pair_requested = False
        self._sent: dict[str, float] = {}
        self._names: dict[str, str] = {}
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="wa")
        self.app = App(cfg, store, send=self.send, typing=self.typing, owner_chats=self.owner_chats)

        self.client = NewClient(str(cfg.wa_db_path))
        self.client.qr(self._on_qr)
        self.client.event(ConnectedEv)(self._on_connected)
        self.client.event(PairStatusEv)(self._on_pair)
        self.client.event(LoggedOutEv)(self._on_logged_out)
        self.client.event(StreamReplacedEv)(self._on_replaced)
        self.client.event(MessageEv)(self._on_message)

    def run(self) -> None:
        """Blocks until stopped."""
        self.client.connect()

    def stop(self) -> None:
        threading.Thread(target=self.client.stop, daemon=True).start()

    # --- pairing -----------------------------------------------------------
    def _on_qr(self, client, data: bytes) -> None:
        if self.pair_phone:
            if not self._pair_requested:
                self._pair_requested = True
                threading.Thread(target=self._pair_by_phone, daemon=True).start()
            return
        import segno
        print("\nScan with WhatsApp → Settings → Linked devices → Link a device:\n", flush=True)
        segno.make_qr(data).terminal(compact=True)
        print("\n(or rerun with --phone <number> to get a typed code instead)\n", flush=True)

    def _pair_by_phone(self) -> None:
        time.sleep(1)
        try:
            code = self.client.PairPhone(self.pair_phone, True)
        except Exception as exc:
            log.error("could not request a pairing code: %s", exc)
            return
        print(f"\nPairing code: {code}\n"
              "On your phone: WhatsApp → Settings → Linked devices → Link a device →\n"
              "\"Link with phone number instead\", then type the code.\n", flush=True)

    def _on_pair(self, client, ev) -> None:
        log.info("paired as %s", ev.ID.User)

    def _on_logged_out(self, client, ev) -> None:
        self.connected = False
        log.error("WhatsApp logged this device out. Run `tinyagent login` to link again.")
        self.stop()

    def _on_replaced(self, client, ev) -> None:
        # Another process connected with this same WhatsApp link. whatsmeow does
        # not reconnect after that, so exit and let the service manager restart us
        # rather than sit there looking alive but deaf.
        self.connected = False
        self.failed = True
        log.error("another process took over this WhatsApp link (same data directory "
                  "running twice?) — exiting so the service can restart")
        self.stop()

    def _on_connected(self, client, ev) -> None:
        try:
            me = client.get_me()
            self.me_pn, self.me_lid = me.JID.User, me.LID.User
            self.me_name = me.PushName
        except Exception:
            log.exception("could not read own identity")
        self.connected = True
        log.info("WhatsApp connected as %s (%s)", self.me_pn, self.me_name or "?")
        if self.login_only:
            print("Linked. You can now start the agent with `tinyagent run`.", flush=True)
            self.stop()

    # --- outgoing ----------------------------------------------------------
    def _jid(self, chat_id: str):
        from neonize.utils import build_jid
        user, _, server = chat_id.partition("@")
        return build_jid(user, server or USER_SERVER)

    def send(self, chat_id: str, text: str) -> None:
        resp = self.client.send_message(self._jid(chat_id), text)
        now = time.time()
        self._sent[resp.ID] = now
        for key in [k for k, ts in self._sent.items() if now - ts > 3600]:
            del self._sent[key]

    def typing(self, chat_id: str, on: bool) -> None:
        try:
            from neonize.utils.enum import ChatPresence, ChatPresenceMedia
            state = ChatPresence.CHAT_PRESENCE_COMPOSING if on else ChatPresence.CHAT_PRESENCE_PAUSED
            self.client.send_chat_presence(self._jid(chat_id), state,
                                           ChatPresenceMedia.CHAT_PRESENCE_MEDIA_TEXT)
        except Exception:
            pass

    def owner_chats(self) -> list[str]:
        if self.cfg.owners:
            return [f"{n}@{USER_SERVER}" for n in self.cfg.owners]
        return [f"{self.me_pn}@{USER_SERVER}"] if self.me_pn else []

    # --- incoming ----------------------------------------------------------
    def _pn(self, jid) -> str:
        """Phone number for a user JID, resolving WhatsApp's anonymous LIDs when possible."""
        if jid.Server == "lid":
            if jid.User == self.me_lid:
                return self.me_pn
            try:
                pn = self.client.get_pn_from_lid(jid)
                if pn.User:
                    return pn.User
            except Exception:
                pass
            return ""
        return jid.User

    def _group_name(self, jid) -> str:
        key = jid.User
        if key not in self._names:
            try:
                self._names[key] = self.client.get_group_info(jid).GroupName.Name
            except Exception:
                self._names[key] = ""
        return self._names[key]

    def _on_message(self, client, ev) -> None:
        self._pool.submit(self._safe_handle, ev)

    def _safe_handle(self, ev) -> None:
        try:
            self._handle(ev)
        except Exception:
            log.exception("failed to handle message")

    def _handle(self, ev) -> None:
        from neonize.utils.message import extract_text

        info, src = ev.Info, ev.Info.MessageSource
        chat, sender = src.Chat, src.Sender
        log.debug("event %s chat=%s@%s sender=%s@%s", info.ID, chat.User, chat.Server,
                  sender.User, sender.Server)
        if chat.Server not in (USER_SERVER, "lid", "g.us") or info.ID in self._sent:
            return
        ts = info.Timestamp / 1000 if info.Timestamp > 1e12 else info.Timestamp
        if ts and time.time() - ts > STALE_SECONDS:
            return  # backlog delivered after being offline

        text = extract_text(ev.Message) or ""
        is_group = chat.Server == "g.us"
        from_me = bool(src.IsFromMe)
        prefix = self.cfg.reply_prefix.strip()
        if from_me and prefix and text.startswith(prefix):
            return  # our own reply echoed back from another device

        sender_pn = self._pn(sender) or self._pn(src.SenderAlt)
        if is_group:
            chat_id, chat_name = f"{chat.User}@g.us", self._group_name(chat)
            is_self = False
        else:
            chat_pn = self._pn(chat)
            is_self = bool(chat_pn) and chat_pn == self.me_pn
            chat_id = f"{chat_pn}@{USER_SERVER}" if chat_pn else f"{chat.User}@{chat.Server}"
            chat_name = ""
        name = (self.me_name or "Owner") if from_me else (info.Pushname or sender_pn or sender.User)

        images = []
        known = self.store.chat(chat_id)
        if known and known["enabled"] and ev.Message.imageMessage.ListFields():
            try:
                path = self.cfg.media_dir / f"{info.ID}.jpg"
                path.write_bytes(self.client.download_any(ev.Message))
                images.append(str(path))
            except Exception:
                log.exception("image download failed")
        log.info("message in %s from %s (from_me=%s self=%s enabled=%s, %d chars)", chat_id, name,
                 from_me, is_self, bool(known and known["enabled"]), len(text))
        if not text and not images:
            return

        self.app.handle(Incoming(
            chat_id=chat_id, sender=name, text=text,
            is_owner=from_me or (bool(sender_pn) and sender_pn in self.cfg.owners),
            from_me=from_me, is_group=is_group, is_self_chat=is_self,
            chat_name=chat_name or name, images=images,
        ))
