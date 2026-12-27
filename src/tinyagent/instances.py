"""Several independent agents on one machine — one per person.

An instance is nothing more than its own data directory, web port and
background service. The first lives in ~/.tinyagent; one called "ann" lives
in ~/.tinyagent-ann with a service named tinyagent-ann. They share the
machine's `claude` / `codex` login (and so its subscription), and nothing else:
each has its own WhatsApp/Telegram link, conversations, memories and settings.
"""

from __future__ import annotations

import fcntl
import logging
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from .config import load_config, save_settings

log = logging.getLogger("tinyagent.instances")

MAIN = "main"
START_WAIT = 10   # seconds to wait for a new instance to come up
UNIT = """\
[Unit]
Description=tinyagent{suffix} — personal agent
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={exe} run
Environment=TINYAGENT_HOME={home}
Environment=PATH={path}
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
"""


def root() -> Path:
    return Path.home() / ".tinyagent"


def home_of(name: str) -> Path:
    return root() if name in ("", MAIN) else Path(f"{root()}-{name}")


def name_of(home: Path) -> str:
    """The instance name for a data directory ('main' for the default or any unusual path)."""
    prefix = f"{root()}-"
    return str(home)[len(prefix):] if str(home).startswith(prefix) else MAIN


def clean_name(name: str) -> str:
    name = "-".join(name.strip().lower().split())
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,19}", name) or name == MAIN:
        raise ValueError("use a short name of letters, digits and dashes, e.g. ann")
    return name


def is_running(home: Path) -> bool:
    """A running agent holds a lock on its data directory."""
    try:
        with open(home / "tinyagent.lock", "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(handle, fcntl.LOCK_UN)
        return False
    except OSError:
        return True


def list_instances(current: Path | None = None) -> list[dict]:
    homes = [root()] + sorted(p for p in root().parent.glob(f"{root().name}-*") if p.is_dir())
    out = []
    for home in homes:
        if not (home / "config.toml").exists():
            continue
        out.append({"name": name_of(home), "home": str(home), "port": load_config(home).web.port,
                    "running": is_running(home), "current": current is not None and home == current})
    return out


def free_port(taken: set[int], start: int = 8788) -> int:
    port = start
    while True:
        if port not in taken:
            with socket.socket() as probe:
                try:
                    probe.bind(("127.0.0.1", port))
                    return port
                except OSError:
                    pass
        port += 1


# --- background service ----------------------------------------------------------
def manager() -> str:
    if sys.platform == "darwin":
        return "launchd"
    if shutil.which("systemctl") and subprocess.run(
            ["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0:
        return "systemd"
    return "none"


def service_name(home: Path) -> str:
    name = name_of(home)
    return "tinyagent" if name == MAIN else f"tinyagent-{name}"


def launchd_label(home: Path) -> str:
    name = name_of(home)
    return "com.tinyagent.agent" if name == MAIN else f"com.tinyagent.{name}"


def service_file(home: Path) -> tuple[Path, str]:
    """Where the service definition goes and what it contains (for this platform)."""
    exe = shutil.which("tinyagent") or f"{sys.executable} -m tinyagent"
    path = os.environ.get("PATH", "")
    if sys.platform == "darwin":
        label, log_file = launchd_label(home), str(home / "tinyagent.log")
        content = plistlib.dumps({
            "Label": label, "ProgramArguments": exe.split() + ["run"],
            "EnvironmentVariables": {"PATH": path, "TINYAGENT_HOME": str(home)},
            "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10,
            "StandardOutPath": log_file, "StandardErrorPath": log_file,
        }).decode()
        return Path.home() / f"Library/LaunchAgents/{label}.plist", content
    name = name_of(home)
    content = UNIT.format(exe=exe, home=home, path=path, suffix="" if name == MAIN else f" ({name})")
    return Path.home() / f".config/systemd/user/{service_name(home)}.service", content


def _run(*cmd: str) -> None:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)}: {(result.stderr or result.stdout).strip()}")


def start_service(home: Path) -> str:
    """Install and start the instance's service. Returns how it is being kept running."""
    kind = manager()
    if kind == "none":
        # No service manager (a container): run it detached; it will not survive a reboot.
        log_file = open(home / "tinyagent.log", "a")
        subprocess.Popen([sys.executable, "-m", "tinyagent", "run"], stdout=log_file, stderr=log_file,
                         stdin=subprocess.DEVNULL, start_new_session=True,
                         env={**os.environ, "TINYAGENT_HOME": str(home)})
        return "process"
    target, content = service_file(home)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    if kind == "launchd":
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{launchd_label(home)}"], capture_output=True)
        _run("launchctl", "bootstrap", f"gui/{os.getuid()}", str(target))
    else:
        _run("systemctl", "--user", "daemon-reload")
        _run("systemctl", "--user", "enable", "--now", service_name(home))
    return kind


def stop_service(home: Path) -> None:
    kind = manager()
    target, _ = service_file(home)
    if kind == "launchd":
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{launchd_label(home)}"], capture_output=True)
    elif kind == "systemd":
        subprocess.run(["systemctl", "--user", "disable", "--now", service_name(home)], capture_output=True)
    target.unlink(missing_ok=True)
    if kind == "systemd":
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)


# --- adding and removing -----------------------------------------------------------
def add(name: str, listen: str = "127.0.0.1") -> dict:
    """Create and start an instance. Returns {name, home, port, service}."""
    name = clean_name(name)
    home = home_of(name)
    if (home / "config.toml").exists():
        raise ValueError(f"there is already an agent called {name}")
    taken = {i["port"] for i in list_instances()}
    cfg = load_config(home)                     # creates the directory and a default config
    port = free_port(taken)
    save_settings(cfg, {"web.port": port, "web.listen": listen})
    service = start_service(home)
    deadline = time.time() + START_WAIT         # give it a moment to come up
    while time.time() < deadline and not is_running(home):
        time.sleep(0.25)
    log.info("added instance %s on port %s (%s)", name, port, service)
    return {"name": name, "home": str(home), "port": port, "service": service}


def remove(name: str) -> Path:
    """Stop an instance and remove its service. Its data directory is left in place."""
    name = clean_name(name)
    home = home_of(name)
    if not (home / "config.toml").exists():
        raise ValueError(f"there is no agent called {name}")
    stop_service(home)
    return home
