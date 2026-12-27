"""A periodic self-check: are the model CLIs still answering?

An assistant that only runs when spoken to can be broken for days before
anyone notices — a subscription login expires, a model is retired. Once in a
while this asks every installed CLI a one-word question and tells the owner
when one stops, or starts, working.
"""

from __future__ import annotations

import logging
import threading
import time

from . import backends
from .core import App

log = logging.getLogger("tinyagent.health")

FIRST_CHECK_AFTER = 120


class Health:
    def __init__(self, app: App):
        self.app, self.cfg, self.store = app, app.cfg, app.store
        self.status: dict[str, dict] = {}   # backend -> {"ok", "error", "ts"}
        self._stop = threading.Event()

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.loop, name="health", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()

    def loop(self) -> None:
        wait = FIRST_CHECK_AFTER
        while not self._stop.wait(wait):
            wait = 600
            hours = self.cfg.health_hours
            last = max((s["ts"] for s in self.status.values()), default=0)
            if hours <= 0 or time.time() - last < hours * 3600:
                continue
            try:
                self.check()
            except Exception:
                log.exception("health check failed")

    def check(self) -> dict[str, dict]:
        """Ask each installed backend once; notify the owner about changes."""
        request = backends.Request(system="Answer with the single word: OK", prompt="Are you there?",
                                   conv_id=0, actor="health", tools=False)
        installed = backends.available(self.cfg)
        for name in installed:
            try:
                backends.run(self.cfg, name, request)
                result = {"ok": True, "error": "", "ts": time.time()}
            except backends.BackendError as exc:
                result = {"ok": False, "error": str(exc)[:300], "ts": time.time()}
            self.status[name] = result
            was = self.store.kv_get(f"health:{name}")      # "ok", "bad" or unknown
            now = "ok" if result["ok"] else "bad"
            if now != was:
                self.store.kv_set(f"health:{name}", now)
                self._announce(name, result, was, installed)
        for name in [n for n in self.status if n not in installed]:
            del self.status[name]
        self.app.report_model_problems()
        return self.status

    def _announce(self, name: str, result: dict, was: str | None, installed: list[str]) -> None:
        if result["ok"]:
            if was == "bad":
                log.info("%s is answering again", name)
                self.app.notify_owner(f"✅ {name} is answering again.")
            return
        log.warning("%s is not answering: %s", name, result["error"])
        others = [n for n in installed if n != name and self.status.get(n, {}).get("ok", True)]
        fix = {"claude": "run `claude` on the machine and sign in again",
               "codex": "run `codex login` on the machine"}.get(name, "check it on the machine")
        self.app.notify_owner(
            f"⚠️ {name} has stopped answering: {result['error']}\n"
            + (f"I am using {', '.join(others)} meanwhile. " if others else "I cannot answer until this is fixed. ")
            + f"If the sign-in expired, {fix}.")

    def state(self) -> dict:
        return {name: {"ok": s["ok"], "error": s["error"], "checked": time.strftime("%m-%d %H:%M", time.localtime(s["ts"]))}
                for name, s in self.status.items()}
