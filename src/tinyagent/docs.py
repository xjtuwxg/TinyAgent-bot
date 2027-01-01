"""Documents people send in, and the library of those worth keeping.

A file sent to a chat lands in the media folder with its text pulled out next
to it (`x.pdf` and `x.pdf.txt`). The model reads that text through the
`doc_read` tool and, when asked to keep the document, files it with
`doc_save`: the original and its text are copied into the library folder and
a row with a title and a page of key points goes in the database.

The library holds policies, contracts and the like, so it is closed by
default: only chats the owner opened it in (their own private line, and any
chat switched on from the settings page or with /docs on) can read or add.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path

from .config import Config
from .schedule import clean_due
from .store import Store

log = logging.getLogger(__name__)

MAX_BYTES = 25 * 1024 * 1024
PAGE_CHARS = 12000          # one `doc_read` page
MAX_SUMMARY = 6000
TEXT_TYPES = (".txt", ".md", ".csv", ".json", ".html", ".htm", ".eml")
PICTURES = (".jpg", ".jpeg", ".png", ".webp", ".gif")
MAX_OUTGOING = 5            # files with one reply
CLOSED = ("The document library is not open in this chat. The owner can open it on the settings "
          "page (Chats) or by sending /docs on here.")


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w.\- ]+", "_", Path(name or "file").name).strip(" .") or "file"
    stem, dot, ext = name.rpartition(".")
    return (stem[:80] + dot + ext[:10]) if dot else name[:80]


def extract(path: Path) -> str:
    """The text of a file, '' when there is none to be had (a scan, a picture, an unknown type)."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".pdf":
            from pypdf import PdfReader
            pages = []
            for number, page in enumerate(PdfReader(str(path)).pages, 1):
                text = (page.extract_text() or "").strip()
                if text:
                    pages.append(f"[page {number}]\n{text}")
            return "\n\n".join(pages)
        if suffix in TEXT_TYPES:
            return path.read_text(errors="replace")
    except Exception as exc:   # a broken or protected file must not take the message down with it
        log.warning("could not read the text of %s: %s", path.name, exc)
    return ""


def receive(cfg: Config, data: bytes, name: str, key: str) -> str:
    """Keep a file someone sent; returns its path. `key` makes the name unique."""
    if len(data) > MAX_BYTES:
        raise ValueError(f"file is larger than {MAX_BYTES // 1024 // 1024} MB")
    cfg.media_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.media_dir / f"{safe_name(key)[:40]}-{safe_name(name)}"
    path.write_bytes(data)
    text = extract(path)
    if text:
        Path(str(path) + ".txt").write_text(text)
    return str(path)


def pages_of(text: str) -> list[str]:
    return [text[i:i + PAGE_CHARS] for i in range(0, len(text), PAGE_CHARS)] or [""]


def find_in(text: str, query: str, limit: int = 8) -> str:
    """Passages of `text` that mention the words of `query`, with some context."""
    words = [w for w in re.split(r"\s+", query.lower()) if w]
    low, hits, last = text.lower(), [], -1
    for match in re.finditer("|".join(re.escape(w) for w in words), low):
        start = max(0, match.start() - 300)
        if start < last:
            continue   # inside the passage before
        last = min(len(text), match.end() + 500)
        hits.append(f"(page {start // PAGE_CHARS + 1}) …{text[start:last].strip()}…")
        if len(hits) >= limit:
            break
    return "\n\n".join(hits)


class Library:
    def __init__(self, cfg: Config, store: Store):
        self.cfg, self.store = cfg, store

    def open_in(self, chat_id: str) -> bool:
        chat = self.store.chat(chat_id) if chat_id else None
        return bool(chat and chat["docs"])

    def _upload(self, ref: str) -> Path:
        """A path from the transcript, checked to be a file that really was sent in."""
        path = Path(ref).resolve()
        if self.cfg.media_dir.resolve() not in path.parents or not path.is_file():
            raise ValueError(f"{ref} is not a file that was sent to me")
        return path

    def sendable(self, ref: str, chat_id: str) -> tuple[Path, str]:
        """The file a reference names and the name to send it under, if it may go to this chat.

        `#3` (or `#3/2`) is an original kept in the library; anything else is a path,
        which must lie in the folder of received files, the agent's working folder,
        or the library. Nothing else on the machine can be sent.
        """
        ref = str(ref).strip()
        number = re.fullmatch(r"#?(\d+)(?:/(\d+))?", ref)
        if number:
            row = self.store.doc(int(number[1]))
            names = json.loads(row["files"] or "[]") if row else []
            which = int(number[2] or 1)
            if not 1 <= which <= len(names):
                raise ValueError(f"no such file in the library: {ref}")
            path = self.cfg.docs_dir / names[which - 1]
        else:
            path = Path(ref).expanduser()
            path = (path if path.is_absolute() else self.cfg.workspace / path).resolve()
        roots = {"library": self.cfg.docs_dir, "received": self.cfg.media_dir, "made": self.cfg.workspace}
        where = next((k for k, root in roots.items() if root.resolve() in path.resolve().parents), None)
        if where is None or not path.is_file():
            raise ValueError(f"{ref} is not a file I can send: only files sent to me, files in my working "
                             "folder and documents in the library")
        if where == "library" and not self.open_in(chat_id):
            raise ValueError(CLOSED)
        if path.stat().st_size > MAX_BYTES:
            raise ValueError(f"{path.name} is larger than {MAX_BYTES // 1024 // 1024} MB")
        name = path.name
        if where == "library":
            name = name.split("-", 2)[-1]
        elif where == "received" and "-" in name and not name.lower().endswith(PICTURES):
            name = name.partition("-")[2]      # "<message id>-<name>"
        return path, name

    def upload_text(self, ref: str) -> str:
        sidecar = Path(str(self._upload(ref)) + ".txt")
        return sidecar.read_text() if sidecar.exists() else ""

    def text(self, doc_id: int) -> str:
        path = self.cfg.docs_dir / f"{doc_id}.txt"
        return path.read_text() if path.exists() else ""

    def save(self, files: list[str], title: str, kind: str = "", summary: str = "", expires: str = "",
             text: str = "", who: str = "") -> int:
        title = title.strip()[:200]
        if not title:
            raise ValueError("give the document a title")
        if not files:
            raise ValueError("name the file(s) to keep, as shown in the transcript")
        sources = [self._upload(f) for f in files]
        parts = [Path(str(p) + ".txt").read_text() for p in sources if Path(str(p) + ".txt").exists()]
        if text.strip():
            parts.append(text.strip())
        if not any(parts):
            raise ValueError("no text could be read from the file(s) — read the pages yourself and pass "
                             "what they say, in full, as `text`")
        doc_id = self.store.add_doc(title, kind.strip()[:40], summary.strip()[:MAX_SUMMARY],
                                    clean_due(expires)[:10], who)
        self.cfg.docs_dir.mkdir(parents=True, exist_ok=True)
        names = []
        for number, source in enumerate(sources, 1):
            name = f"{doc_id}-{number}-{safe_name(source.name.partition('-')[2] or source.name)}"
            shutil.copyfile(source, self.cfg.docs_dir / name)
            names.append(name)
        body = "\n\n".join(parts)
        (self.cfg.docs_dir / f"{doc_id}.txt").write_text(body)
        self.store.update_doc(doc_id, files=json.dumps(names), chars=len(body))
        return doc_id

    def delete(self, doc_id: int) -> bool:
        row = self.store.doc(doc_id)
        if row is None:
            return False
        for name in json.loads(row["files"] or "[]") + [f"{doc_id}.txt"]:
            (self.cfg.docs_dir / name).unlink(missing_ok=True)
        self.store.delete_doc(doc_id)
        return True
