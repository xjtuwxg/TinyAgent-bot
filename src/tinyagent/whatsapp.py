"""WhatsApp channel: tinyagent joins your account as a linked device.

Uses neonize (whatsmeow) — the same protocol as WhatsApp Web. The connection
is outbound only, so the host needs no public IP, open port or webhook; a
machine that can reach the internet from behind Tailscale/NAT is enough.
"""

from __future__ import annotations

import logging
import mimetypes
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

from .config import Config, digits
from .core import App, Incoming
from .docs import MAX_BYTES, receive
from .store import Store
from .voice import hear

log = logging.getLogger("tinyagent.whatsapp")

STALE_SECONDS = 600
USER_SERVER = "s.whatsapp.net"


def _without_libmagic() -> None:
    """Let neonize load on machines that lack the libmagic system library.

    neonize imports python-magic at the top, which needs libmagic (absent on a
    stock Mac and on slim Linux images). It only uses it to guess the type of
    media being uploaded; tinyagent sends text, so a stand-in is enough.
    """
    try:
        import magic  # noqa: F401
    except ImportError:
        stub = types.ModuleType("magic")
        stub.from_buffer = lambda data, mime=False: "application/octet-stream"
        stub.from_file = lambda path, mime=False: "application/octet-stream"
        sys.modules["magic"] = stub
        log.info("libmagic is not installed; continuing without it (text messages only need none)")


# WhatsApp shows the first code for 60 s and each later one for 20 s, then stops
# issuing them. A code older than that (plus slack) means the round is over.
QR_FIRST_SECONDS, QR_NEXT_SECONDS, QR_SLACK = 60, 20, 6
PAIR_CODE_SECONDS = 180


class WhatsApp:
    """Owns the WhatsApp connection for the life of the process.

    The underlying client is disposable: when its QR codes run out, or the
    device is unlinked, it is stopped and a fresh one is started in its place,
    so the web UI can always offer a code to scan without a restart.
    """

    def __init__(self, cfg: Config, store: Store, app: App | None = None, pair_phone: str = "",
                 login_only: bool = False):
        self.cfg, self.store, self.app = cfg, store, app
        self.pair_phone, self.login_only = digits(pair_phone), login_only
        self.connected = False
        self.linked: bool | None = None   # None until the first client reports
        self.failed = False  # ended in a way the service manager should retry
        self.me_pn = self.me_lid = self.me_name = ""
        self.qr: bytes = b""              # latest code to scan, for the web UI
        self.qr_ts = 0.0
        self.qr_count = 0
        self.pair_code = ""
        self.pair_code_until = 0.0
        self._quit = False
        self._pair_requested = False
        self._sent: dict[str, float] = {}
        self._names: dict[str, str] = {}
        self._groups: tuple[float, list[dict]] = (0.0, [])
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="wa")
        self.client = None
        self._new_client()

    def _new_client(self) -> None:
        _without_libmagic()
        from neonize.client import NewClient
        from neonize.events import (ConnectedEv, LoggedOutEv, MessageEv, PairStatusEv,
                                    StreamReplacedEv)
        self.connected = False
        self.qr, self.qr_ts, self.qr_count = b"", 0.0, 0
        self.pair_code, self._pair_requested = "", False
        client = NewClient(str(self.cfg.wa_db_path))
        client.qr(self._on_qr)
        client.event(ConnectedEv)(self._on_connected)
        client.event(PairStatusEv)(self._on_pair)
        client.event(LoggedOutEv)(self._on_logged_out)
        client.event(StreamReplacedEv)(self._on_replaced)
        client.event(MessageEv)(self._on_message)
        self.client = client

    def run(self) -> None:
        """Blocks until stopped."""
        if not self.login_only:
            threading.Thread(target=self._watch_qr, name="wa-qr", daemon=True).start()
        while True:
            try:
                if not (self.login_only or self.cfg.whatsapp.enabled):
                    # Switched off in the settings (someone using only Telegram, say):
                    # stay idle, and notice when it is switched back on.
                    self.connected, self.linked = False, None
                    time.sleep(2)
                    if not self._quit:
                        continue
                else:
                    self.client.connect()  # returns once the client is stopped
            except KeyboardInterrupt:
                self._quit = True
            # Ctrl-C and SIGTERM end `connect` the same way a deliberate restart
            # does, so `_quit` is what tells shutting down from starting over.
            if self._quit or self.failed or self.login_only:
                return
            log.info("restarting the WhatsApp client")
            time.sleep(1)
            self._new_client()

    def stop(self) -> None:
        """Shut down for good."""
        self._quit = True
        threading.Thread(target=self.client.stop, daemon=True).start()

    def restart(self) -> None:
        """Drop this client; `run` brings up a fresh one (new QR codes if unlinked)."""
        threading.Thread(target=self.client.stop, daemon=True).start()

    def state(self) -> dict:
        qr = ""
        if self.linked is False and self.qr:
            import segno
            qr = segno.make_qr(self.qr).svg_inline(scale=5, border=2, omitsize=True)
        return {"enabled": self.cfg.whatsapp.enabled, "linked": self.linked, "connected": self.connected,
                "number": self.me_pn, "name": self.me_name, "qr": qr,
                "pair_code": "" if self.linked else self.pair_code}

    def known_chats(self) -> list[dict]:
        chats = []
        if self.me_pn:
            chats.append({"chat_id": f"{self.me_pn}@{USER_SERVER}", "name": "Message yourself", "kind": "self"})
        return chats + [dict(g, kind="group") for g in self.groups()]

    def _watch_qr(self) -> None:
        while not self._quit:
            time.sleep(5)
            now = time.time()
            life = (QR_FIRST_SECONDS if self.qr_count <= 1 else QR_NEXT_SECONDS) + QR_SLACK
            if (self.linked is False and self.qr_ts and now - self.qr_ts > life
                    and now > self.pair_code_until):
                self.qr_ts = 0.0
                self.restart()

    # --- pairing -----------------------------------------------------------
    def _on_qr(self, client, data: bytes) -> None:
        first = self.linked is not False or not self.qr
        self.linked = False
        self.qr, self.qr_ts = bytes(data), time.time()
        self.qr_count += 1
        if self.pair_phone:
            if not self._pair_requested:
                self._pair_requested = True
                threading.Thread(target=self._pair_by_phone, daemon=True).start()
            return
        if not self.login_only:
            if first:
                log.info("WhatsApp is not linked yet — open the web UI (`tinyagent web` prints "
                         "the address) to scan the code, or run `tinyagent login`")
            return
        import segno
        print("\nScan with WhatsApp → Settings → Linked devices → Link a device:\n", flush=True)
        segno.make_qr(data).terminal(compact=True)
        print("\n(or rerun with --phone <number> to get a typed code instead)\n", flush=True)

    def request_pair_code(self, phone: str) -> str:
        """Ask WhatsApp for a code the user types on their phone instead of scanning."""
        phone = digits(phone)
        if len(phone) < 7:
            raise ValueError("enter the full number with country code, digits only")
        if self.linked:
            raise ValueError("already linked")
        code = self.client.PairPhone(phone, True)
        self.pair_code, self.pair_code_until = code, time.time() + PAIR_CODE_SECONDS
        return code

    def _pair_by_phone(self) -> None:
        time.sleep(1)
        try:
            code = self.request_pair_code(self.pair_phone)
        except Exception as exc:
            log.error("could not request a pairing code: %s", exc)
            return
        print(f"\nPairing code: {code}\n"
              "On your phone: WhatsApp → Settings → Linked devices → Link a device →\n"
              "\"Link with phone number instead\", then type the code.\n", flush=True)

    def unlink(self) -> None:
        """Log this device out of WhatsApp and get ready to link again."""
        try:
            self.client.logout()
        except Exception as exc:
            log.warning("logout: %s", exc)
        self.linked, self.connected, self.me_pn, self.me_name = False, False, "", ""
        self.restart()

    def groups(self) -> list[dict]:
        """Groups this account is in: [{chat_id, name}], cached for a minute."""
        ts, cached = self._groups
        if not self.connected or time.time() - ts < 60:
            return cached
        try:
            found = [{"chat_id": f"{g.JID.User}@g.us", "name": g.GroupName.Name or g.JID.User}
                     for g in self.client.get_joined_groups()]
            found.sort(key=lambda g: g["name"].lower())
        except Exception as exc:
            log.warning("could not list groups: %s", exc)
            found = cached
        self._groups = (time.time(), found)
        return found

    def _on_pair(self, client, ev) -> None:
        log.info("paired as %s", ev.ID.User)

    def _on_logged_out(self, client, ev) -> None:
        self.connected, self.linked = False, False
        if self.login_only:
            log.error("WhatsApp logged this device out. Run `tinyagent login` to link again.")
            self.stop()
        else:
            log.error("WhatsApp logged this device out — link it again from the web UI")
            self.restart()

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
        self.connected, self.linked = True, True
        self.qr, self.pair_code = b"", ""
        log.info("WhatsApp connected as %s (%s)", self.me_pn, self.me_name or "?")
        if self.login_only:
            print("Linked. You can now start the agent with `tinyagent run`.", flush=True)
            self.stop()

    # --- outgoing ----------------------------------------------------------
    def _jid(self, chat_id: str):
        from neonize.utils import build_jid
        user, _, server = chat_id.partition("@")
        return build_jid(user, server or USER_SERVER)

    def send_file(self, chat_id: str, path: str, name: str, caption: str = "") -> None:
        jid = self._jid(chat_id)
        if name.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            resp = self.client.send_image(jid, path, caption=caption or None)
        else:
            kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
            resp = self.client.send_document(jid, path, caption=caption or None, title=name, filename=name,
                                             mimetype=kind)
        self._mark_sent(resp)

    def send(self, chat_id: str, text: str) -> None:
        self._mark_sent(self.client.send_message(self._jid(chat_id), text))

    def _mark_sent(self, resp) -> None:
        """Remember what we sent: it comes back as an event and must not be taken for a message to us."""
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
        files = []
        # A document sent with a caption arrives wrapped one level down.
        holder = ev.Message
        if not holder.documentMessage.ListFields():
            holder = ev.Message.documentWithCaptionMessage.message
        doc = holder.documentMessage
        if known and known["enabled"] and doc.ListFields():
            text = text or doc.caption
            try:
                if doc.fileLength > MAX_BYTES:
                    raise ValueError("file too large")
                files.append(receive(self.cfg, self.client.download_any(holder),
                                     doc.fileName or doc.title or "document", info.ID))
            except Exception as exc:
                log.warning("could not keep the document %r: %s", doc.fileName, exc)
                text = (text + "\n" if text else "") + f"[a file, {doc.fileName or 'unnamed'}, could not be received: {exc}]"
        # Speech is only worth the work where every message is answered.
        audio = ev.Message.audioMessage
        if (known and known["enabled"] and known["mode"] == "always" and self.cfg.voice.enabled
                and audio.ListFields()):
            try:
                said = hear(self.cfg, self.client.download_any(ev.Message), info.ID, audio.seconds)
            except Exception as exc:
                log.warning("could not fetch a voice message: %s", exc)
                said = f"[a voice message that could not be listened to: {exc}]"
            text = (text + "\n" if text else "") + said
        log.info("message in %s from %s (from_me=%s self=%s enabled=%s, %d chars)", chat_id, name,
                 from_me, is_self, bool(known and known["enabled"]), len(text))
        if not text and not images and not files:
            return

        self.app.handle(Incoming(
            chat_id=chat_id, sender=name, text=text,
            is_owner=from_me or (bool(sender_pn) and sender_pn in self.cfg.owners),
            from_me=from_me, is_group=is_group, is_self_chat=is_self,
            chat_name=chat_name or name, images=images, files=files,
            sender_id=sender_pn or sender.User,
        ))
