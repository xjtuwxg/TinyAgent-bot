"""Runs due tasks. A plain polling loop — tasks are written by the MCP
server process, so the database is the only queue."""

from __future__ import annotations

import logging
import threading
import time

from . import brief
from .core import App
from .schedule import next_cron

log = logging.getLogger("tinyagent.scheduler")

MAX_FAILURES = 5


class Scheduler:
    def __init__(self, app: App, ready=lambda: True, interval: float = 15):
        self.app, self.ready, self.interval = app, ready, interval
        self._stop = threading.Event()

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.loop, name="scheduler", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()

    def loop(self) -> None:
        while not self._stop.wait(self.interval):
            if self.ready():  # don't burn tasks while the channel is offline
                try:
                    self.tick()
                except Exception:
                    log.exception("scheduler tick failed")

    def tick(self, now: float | None = None) -> int:
        now = now or time.time()
        ran = 0
        try:
            brief.tick(self.app, now)
        except Exception:
            log.exception("the daily briefing could not be started")
        for task in self.app.store.due_tasks(now):
            if self.app.store.chats_of(task["conv_id"]) and not self.app.reachable(task["conv_id"]):
                continue  # its channel is offline right now; keep the task for when it is back
            following = next_cron(task["cron"], self.app.cfg.tz, now) if task["cron"] else None
            if not self.app.store.claim_task(task["id"], task["next_run"], following):
                continue
            ran += 1
            try:
                self.run(task)
                if task["failures"]:
                    self.app.store.set_task_next(task["id"], following, 0)
            except Exception as exc:
                failures = task["failures"] + 1
                log.warning("task %s failed (%s/%s): %s", task["id"], failures, MAX_FAILURES, exc)
                if failures == 1:   # a scheduled job that silently does not happen is the worst kind
                    self.app.notify_owner(f"⚠️ Scheduled task #{task['id']} could not run ({exc}): "
                                          f"{task['prompt'][:120]}", key=f"task:{task['id']}", every=3600)
                # One-off tasks retry in a minute; recurring ones wait for the next slot.
                retry = following if task["cron"] else (now + 60 if failures < MAX_FAILURES else None)
                self.app.store.set_task_next(task["id"], retry, failures)
        return ran

    def run(self, task) -> None:
        log.info("running task %s (%s)", task["id"], task["mode"])
        conv_id = task["conv_id"]
        if task["mode"] == "message":
            text = f"⏰ {task['prompt']}"
            if not self.app.broadcast(conv_id, text):
                raise RuntimeError("no enabled chat to deliver to")
            self.app.store.add_message(conv_id, "assistant", "tinyagent/reminder", text)
            return
        chats = self.app.reachable(conv_id)
        if not chats:
            raise RuntimeError("no enabled chat to deliver to")
        reply = self.app.respond(conv_id, chats[0], task["creator"] or "scheduler",
                                 task_prompt=task["prompt"])
        if reply is None:
            raise RuntimeError("backend failed")
