"""Model backends: the Claude Code and Codex CLIs, run headless.

Both are driven through their own login (subscription OAuth), so tinyagent
never sees an API key. Each reply is one stateless CLI invocation: tinyagent
owns the transcript and replays the recent part of it in the prompt, which is
what lets a conversation switch backend mid-way.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config

log = logging.getLogger("tinyagent.backend")

BACKENDS = ("claude", "codex")


class BackendError(Exception):
    pass


@dataclass
class Request:
    system: str
    prompt: str
    conv_id: int
    actor: str
    images: list[str] = field(default_factory=list)
    chat_id: str = ""   # where the message came from; decides what the tools may open
    # False for untrusted input (e.g. incoming email): the model gets no memory
    # or task tools, no web access, and a read-only sandbox without network.
    tools: bool = True
    # Set by `run` when a configured model is skipped: ask the CLI for its default instead.
    default_model: bool = False


def available(cfg: Config) -> list[str]:
    return [name for name in BACKENDS if shutil.which(getattr(cfg, name).bin)]


def order(cfg: Config, preferred: str = "") -> list[str]:
    """Backends to try, best first."""
    have = available(cfg)
    first = preferred or cfg.backend
    if first == "echo":
        return ["echo"]
    names = [first] if first in BACKENDS else []
    if cfg.fallback or not names:
        names += [n for n in have if n not in names]
    return names


def mcp_command(cfg: Config, req: Request) -> tuple[str, list[str], dict[str, str]]:
    args = ["-m", "tinyagent", "mcp", "--conv", str(req.conv_id), "--actor", req.actor,
            "--chat", req.chat_id]
    return sys.executable, args, {"TINYAGENT_HOME": str(cfg.home)}


def _run(cmd: list[str], stdin: str, cfg: Config) -> subprocess.CompletedProcess:
    log.debug("exec %s", cmd[:3])
    try:
        return subprocess.run(
            cmd, input=stdin, capture_output=True, text=True, timeout=cfg.timeout,
            cwd=cfg.workspace, env={**os.environ, "NO_COLOR": "1"},
        )
    except subprocess.TimeoutExpired:
        raise BackendError(f"timed out after {cfg.timeout}s") from None
    except FileNotFoundError:
        raise BackendError(f"{cmd[0]} is not installed") from None


def run_claude(cfg: Config, req: Request) -> str:
    exe, args, env = mcp_command(cfg, req)
    mcp = {"mcpServers": {"tinyagent": {"command": exe, "args": args, "env": env}}}
    c = cfg.claude
    cmd = [c.bin, "-p", "--output-format", "json", "--no-session-persistence",
           "--system-prompt", req.system, "--strict-mcp-config"]
    if req.tools:
        cmd += [
            "--mcp-config", json.dumps(mcp),
            "--tools", c.allowed_tools,
            "--allowedTools", ",".join(filter(None, ["mcp__tinyagent", c.allowed_tools])),
            "--add-dir", str(cfg.media_dir),
        ]
    else:
        cmd += ["--tools", ""]
    if c.model and not req.default_model:
        cmd += ["--model", c.model]
    cmd += c.extra_args
    proc = _run(cmd, req.prompt, cfg)
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise BackendError((proc.stderr or proc.stdout).strip()[-500:] or f"exit {proc.returncode}") from None
    if isinstance(data, list):  # some versions emit the whole event array
        data = next((e for e in reversed(data) if e.get("type") == "result"), {})
    log.debug("claude usage: %s", data.get("usage"))
    text = (data.get("result") or "").strip()
    if data.get("is_error") or not text:
        raise BackendError(text or data.get("subtype") or f"exit {proc.returncode}")
    return text


def run_codex(cfg: Config, req: Request) -> str:
    exe, args, env = mcp_command(cfg, req)
    c = cfg.codex
    env_toml = "{" + ", ".join(f"{k} = {json.dumps(v)}" for k, v in env.items()) + "}"
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "last.txt"
        sandbox = c.sandbox if req.tools else "read-only"
        cmd = [c.bin, "exec", "--skip-git-repo-check", "--ephemeral", "--json",
               "-C", str(cfg.workspace), "-s", sandbox, "-o", str(out)]
        if req.tools:
            cmd += [
                "-c", f"mcp_servers.tinyagent.command={json.dumps(exe)}",
                "-c", f"mcp_servers.tinyagent.args={json.dumps(args)}",
                "-c", f"mcp_servers.tinyagent.env={env_toml}",
                # `codex exec` has nobody to ask, so without this every call to
                # our own memory/task tools is rejected as "requires approval".
                "-c", 'mcp_servers.tinyagent.default_tools_approval_mode="approve"',
            ]
        if sandbox != "danger-full-access":
            # Under the default on-request policy the model may ask to run a
            # command outside the sandbox, and in exec mode that request was
            # observed to go through some of the time. "never" removes the way out.
            cmd += ["-c", 'approval_policy="never"']
        if sandbox == "workspace-write" and c.network_access:
            cmd += ["-c", "sandbox_workspace_write.network_access=true"]
        if not req.tools:
            cmd += ["--web-search", "disabled"]
        elif c.web_search:
            cmd += ["--web-search", c.web_search]
        if c.model and not req.default_model:
            cmd += ["-m", c.model]
        for image in req.images:
            cmd += ["-i", image]
        cmd += c.extra_args
        cmd.append("-")
        proc = _run(cmd, f"{req.system}\n\n---\n\n{req.prompt}", cfg)
        text = out.read_text().strip() if out.exists() else ""
    reason = ""
    for line in reversed(proc.stdout.splitlines()):  # event stream; the answer is in `out`
        if '"turn.completed"' in line:
            log.debug("codex usage: %s", line[:300])
            break
        if not reason and ('"turn.failed"' in line or '"type":"error"' in line):
            reason = _codex_error(line)
    if proc.returncode != 0 or not text:
        raise BackendError(reason or (proc.stderr or proc.stdout).strip()[-500:] or f"exit {proc.returncode}")
    return text


def _codex_error(line: str) -> str:
    """The human sentence out of one of codex's JSON error events."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return ""
    message = (event.get("error") or {}).get("message") or event.get("message") or ""
    return str(message)[:300]


def run_echo(cfg: Config, req: Request) -> str:
    """Offline backend for tests: answers with the last line of the prompt."""
    return "echo: " + req.prompt.strip().splitlines()[-1]


RUNNERS = {"claude": run_claude, "codex": run_codex, "echo": run_echo}


# Models named in the settings that stopped working: backend -> {"model", "error", "ts"}.
# Whoever can reach the owner (the chat loop, the health check) reports these.
model_problems: dict[str, dict] = {}


def run(cfg: Config, name: str, req: Request) -> str:
    """One backend, forgiving a model name that no longer works.

    Vendors retire models. If a model is named in the settings and the call
    fails, try once more with the CLI's own default; if that answers, the name
    was the problem — note it and carry on rather than go silent.
    """
    runner = RUNNERS[name]
    model = getattr(getattr(cfg, name, None), "model", "")
    try:
        text = runner(cfg, req)
        if model:
            model_problems.pop(name, None)
        return text
    except BackendError as exc:
        if not model or req.default_model or "timed out" in str(exc):
            raise
        try:
            text = runner(cfg, dataclasses.replace(req, default_model=True))
        except BackendError:
            raise exc from None   # not the model's fault; report the original error
        if name not in model_problems or model_problems[name]["model"] != model:
            log.warning("%s: model %r failed (%s); answering with the default model instead", name, model, exc)
        model_problems[name] = {"model": model, "error": str(exc)[:200], "ts": time.time()}
        return text


def complete(cfg: Config, req: Request, preferred: str = "") -> tuple[str, str]:
    """Return (reply, backend_used). Raises BackendError if every backend fails."""
    names = order(cfg, preferred)
    if not names:
        raise BackendError("no backend CLI found — install and log in to `claude` or `codex`")
    errors = []
    for name in names:
        try:
            return run(cfg, name, req), name
        except BackendError as exc:
            log.warning("backend %s failed: %s", name, exc)
            errors.append(f"{name}: {exc}")
    raise BackendError("; ".join(errors))
