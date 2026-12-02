"""The job's log-probs cache (analysis/logprobs.npz) and computing it once.

Since 2026-12-01 the acoustic model starts as soon as the alignment audio exists (the analyze step
queues `pipeline.precompute_logprobs`), while the proxy is still being made: the model is the slow
part of alignment (about 9.5 min for an 18:50 HD newscast on the production server), and it only
needs align.wav. The align step then finds the cache. Whoever computes holds a lock file; anyone else
waits for it instead of computing the same thing twice.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

from app.core.config import get_settings
from app.storage import JobFiles

from . import acoustic
from .logprobs import LogProbs

log = logging.getLogger(__name__)

STALE_LOCK_SECONDS = 600.0  # a lock not touched for this long was left by a worker that died
WAIT_POLL_SECONDS = 2.0
TOUCH_EVERY = 30.0


def lock_path(files: JobFiles) -> Path:
    return files.logprobs.with_name(files.logprobs.name + ".lock")


def cached(files: JobFiles) -> LogProbs | None:
    """The cache if it is newer than align.wav and made by the current method."""
    cache = files.logprobs
    if not cache.exists() or not files.align_audio.exists():
        return None
    if cache.stat().st_mtime < files.align_audio.stat().st_mtime:
        return None
    lp = LogProbs.load(cache)
    return lp if lp.method >= acoustic.METHOD_VERSION else None


def _take_lock(lock: Path) -> bool:
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            if time.time() - lock.stat().st_mtime > STALE_LOCK_SECONDS:
                lock.unlink(missing_ok=True)  # its owner is gone
                return _take_lock(lock)
        except FileNotFoundError:
            return _take_lock(lock)
        return False
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    return True


def get_logprobs(
    files: JobFiles,
    on_progress: Callable[[float], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> LogProbs:
    """The cached log-probs, computing them if needed. Raises acoustic.ModelUnavailable."""
    lp = cached(files)
    if lp is not None:
        return lp
    lock = lock_path(files)
    waited = False
    while not _take_lock(lock):
        if not waited:
            log.info("waiting for log-probs computed elsewhere", extra={"dir": str(files.dir)})
            waited = True
        sleep(WAIT_POLL_SECONDS)
    try:
        lp = cached(files)  # finished while we waited
        if lp is not None:
            return lp
        s = get_settings()
        last_touch = time.monotonic()

        def progress(fraction: float) -> None:
            nonlocal last_touch
            if time.monotonic() - last_touch > TOUCH_EVERY:
                lock.touch()  # still alive
                last_touch = time.monotonic()
            if on_progress:
                on_progress(fraction)

        started = time.monotonic()
        lp = acoustic.compute_logprobs(
            files.align_audio,
            s.align_model,
            chunk_seconds=s.align_chunk_seconds,
            threads=s.align_threads,
            processes=s.align_processes,
            on_progress=progress,
        )
        if not files.align_audio.exists():
            return lp  # the job was deleted meanwhile: leave no files behind
        lp.save(files.logprobs)
        log.info(
            "log-probs computed",
            extra={"dir": str(files.dir), "seconds": round(time.monotonic() - started, 1),
                   "audio_seconds": round(lp.duration, 1)},
        )
        return lp
    finally:
        lock.unlink(missing_ok=True)
