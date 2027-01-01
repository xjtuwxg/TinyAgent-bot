"""Voice messages: turn what someone said into text the agent can read.

Neither model CLI listens to audio, so speech is transcribed on this machine
with faster-whisper — an optional extra (`pip install "tinyagent-bot[voice]"`),
because it brings a few hundred megabytes of model with it. Nothing is sent
anywhere: the recording is decoded and transcribed locally, then dropped.

The speech model is downloaded once, the first time a voice message arrives,
and stays loaded afterwards; on a small machine the first transcription is
therefore slow and later ones take a few seconds.
"""

from __future__ import annotations

import importlib.util
import logging
import threading
import time
from pathlib import Path

from .config import Config

log = logging.getLogger(__name__)

MAX_SECONDS = 600            # longer recordings are not transcribed
MAX_BYTES = 20 * 1024 * 1024
MARK = "[voice message]"
INSTALL = 'pip install "tinyagent-bot[voice]"'

_lock = threading.Lock()
_loaded: dict[str, object] = {}


def installed() -> bool:
    return importlib.util.find_spec("faster_whisper") is not None


def _model(name: str):
    if name not in _loaded:
        from faster_whisper import WhisperModel
        log.info("loading the speech model %r (downloaded on first use)", name)
        _loaded.clear()   # one model in memory at a time
        _loaded[name] = WhisperModel(name, device="cpu", compute_type="int8")
    return _loaded[name]


def samples(path: Path):
    """A recording as the 16 kHz mono floats the speech model takes.

    Decoded here rather than by faster-whisper, whose own reader passes PyAV an
    argument that newer PyAV releases no longer accept.
    """
    import av
    import numpy as np
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    chunks = []
    with av.open(str(path)) as container:
        for frame in container.decode(audio=0):
            chunks += [out.to_ndarray().reshape(-1) for out in resampler.resample(frame)]
        chunks += [out.to_ndarray().reshape(-1) for out in resampler.resample(None)]   # what it held back
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def transcribe(cfg: Config, path: Path) -> str:
    """The words spoken in an audio file. Raises when speech can not be transcribed here."""
    if not installed():
        raise RuntimeError(f"voice is not set up on this machine ({INSTALL})")
    with _lock:   # one at a time: a small machine has no room for two
        started = time.time()
        segments, info = _model(cfg.voice.model).transcribe(
            samples(path), language=cfg.voice.language or None, vad_filter=True)
        text = " ".join(s.text.strip() for s in segments).strip()
        log.info("transcribed %.0fs of speech (%s) in %.1fs", info.duration, info.language, time.time() - started)
    return text


def hear(cfg: Config, data: bytes, key: str, seconds: float = 0) -> str:
    """What to put in the transcript for a voice message: its words, or why they are missing."""
    try:
        if seconds > MAX_SECONDS:
            raise ValueError(f"it is longer than {MAX_SECONDS // 60} minutes")
        if len(data) > MAX_BYTES:
            raise ValueError("the recording is too large")
        cfg.media_dir.mkdir(parents=True, exist_ok=True)
        path = cfg.media_dir / f"{key}.ogg"
        path.write_bytes(data)
        try:
            text = transcribe(cfg, path)
        finally:
            path.unlink(missing_ok=True)   # the words are kept, the recording is not
        if not text:
            raise ValueError("no speech could be made out")
        return f"{MARK} {text}"
    except Exception as exc:
        log.warning("a voice message could not be transcribed: %s", exc)
        return f"[a voice message that could not be listened to: {exc}]"
