"""wav2vec2 CTC acoustic model (spec 5.5-2): alignment audio → LogProbs.

Runs locally on CPU; audio never leaves the server. The model is loaded once per worker process
and kept in memory (the `align` worker runs one task at a time).

Needs the `model` extra (torch, transformers, soundfile). Imported lazily so the API and the
other workers do not need PyTorch.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from .logprobs import LogProbs

log = logging.getLogger(__name__)

SAMPLE_RATE = 16_000
_lock = threading.Lock()
_loaded: dict[str, tuple[Any, Any]] = {}


class ModelUnavailable(Exception):
    """PyTorch/transformers are not installed or the model cannot be loaded."""


def load_model(model_id: str) -> tuple[Any, Any]:
    with _lock:
        if model_id not in _loaded:
            # Plain HTTP download: the Xet protocol is blocked on some networks (CLAUDE.md).
            os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
            try:
                from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor
            except ImportError as e:
                raise ModelUnavailable(
                    "정렬 모델 패키지(torch, transformers)가 설치돼 있지 않습니다 (pip install '.[model]')"
                ) from e
            started = time.monotonic()
            try:
                processor = Wav2Vec2Processor.from_pretrained(model_id)
                model = Wav2Vec2ForCTC.from_pretrained(model_id).eval()
            except OSError as e:
                raise ModelUnavailable(f"정렬 모델을 불러오지 못했습니다 ({model_id}): {e}") from e
            _loaded[model_id] = (processor, model)
            log.info("alignment model loaded", extra={"model": model_id, "seconds": round(time.monotonic() - started, 1)})
        return _loaded[model_id]


def load_processor(model_id: str) -> Any:
    """The tokenizer/feature extractor only (the vocabulary and the blank id), without the model."""
    with _lock:
        if model_id in _loaded:
            return _loaded[model_id][0]
    if model_id not in _processors:
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
        try:
            from transformers import Wav2Vec2Processor

            _processors[model_id] = Wav2Vec2Processor.from_pretrained(model_id)
        except (ImportError, OSError) as e:
            raise ModelUnavailable(f"정렬 모델을 불러오지 못했습니다 ({model_id}): {e}") from e
    return _processors[model_id]


_processors: dict[str, Any] = {}


def _logits_fn(model_id: str) -> Callable[[np.ndarray], np.ndarray]:
    import torch

    processor, model = load_model(model_id)

    def logits(x: np.ndarray) -> np.ndarray:
        inp = processor(x, sampling_rate=SAMPLE_RATE, return_tensors="pt").input_values
        with torch.inference_mode():
            return torch.log_softmax(model(inp).logits[0], dim=-1).numpy()

    return logits


def _run_here(model_id: str, threads: int, chunks: list[np.ndarray], on_progress) -> list[np.ndarray]:
    import torch

    torch.set_num_threads(threads)
    logits = _logits_fn(model_id)
    outs = []
    for k, x in enumerate(chunks, 1):
        outs.append(logits(x))
        if on_progress:
            on_progress(k / len(chunks))
    return outs


# One pool per (model, processes, threads), kept for the worker's lifetime so the model is loaded
# once per pool process, not per job.
_pools: dict[tuple[str, int, int], Any] = {}
_pool_fn: dict[str, Callable[[np.ndarray], np.ndarray]] = {}


def _pool_init(model_id: str, threads: int) -> None:
    import torch

    torch.set_num_threads(threads)
    _pool_fn["logits"] = _logits_fn(model_id)


def _pool_chunk(x: np.ndarray) -> np.ndarray:
    return _pool_fn["logits"](x)


def _run_in_pool(
    model_id: str, processes: int, threads: int, chunks: list[np.ndarray], on_progress
) -> list[np.ndarray] | None:
    from concurrent.futures import ProcessPoolExecutor
    from concurrent.futures.process import BrokenProcessPool
    from multiprocessing import get_context

    key = (model_id, processes, threads)
    try:
        pool = _pools.get(key)
        if pool is None:
            pool = ProcessPoolExecutor(processes, mp_context=get_context("spawn"), initializer=_pool_init,
                                       initargs=(model_id, threads))
            _pools[key] = pool
        futures = [pool.submit(_pool_chunk, x) for x in chunks]
        outs = []
        for k, f in enumerate(futures, 1):
            outs.append(f.result())
            if on_progress:
                on_progress(k / len(chunks))
        return outs
    except (AssertionError, BrokenProcessPool, OSError) as e:
        # AssertionError: "daemonic processes are not allowed to have children" (Celery prefork)
        log.warning("alignment process pool unavailable, computing in this process",
                    extra={"error": f"{type(e).__name__}: {e}"[:200]})
        bad = _pools.pop(key, None)
        if bad is not None:
            bad.shutdown(wait=False, cancel_futures=True)
        return None


FAKE_SILENT = "fake:silent"


def silent(wav: Path) -> LogProbs:
    import wave

    with wave.open(str(wav)) as w:
        seconds = w.getnframes() / w.getframerate()
    frame = 0.02
    vocab = ["<pad>", "|", *"가나다라마바사아자차카타파하"]
    lpz = np.full((max(1, int(round(seconds / frame))), len(vocab)), -12.0, dtype=np.float32)
    lpz[:, 0] = -0.05
    return LogProbs(lpz=lpz, frame_sec=frame, offset=0.0, vocab=vocab, blank=0, method=METHOD_VERSION)


# Bump when the computation changes so cached logprobs.npz files are recomputed (pipeline/handlers.py).
# 2 (2026-12-01): the last chunk is fed at full length (chunk_spans).
METHOD_VERSION = 2


def chunk_spans(n: int, step: int, ctx: int) -> list[tuple[int, int, int]]:
    """(i, lo, hi) per chunk: frames for samples [i, i + step) are taken from the model run on [lo, hi).

    The model normalises each input on its own, so a short, mostly quiet last chunk comes out flat
    (every syllable looks fairly likely) and the aligner dumps text there: 11-30 뉴스데스크, the last
    10 s after the closing pulled items 13 and 14 off their speech. The last chunk therefore reaches
    back so the model always hears a full chunk."""
    spans = []
    for i in range(0, n, step):
        hi = min(n, i + step + ctx)
        lo = max(0, min(i - ctx, hi - step - 2 * ctx))
        spans.append((i, lo, hi))
    return spans


def compute_logprobs(
    wav: Path,
    model_id: str,
    *,
    chunk_seconds: float = 20.0,
    context_seconds: float = 1.0,
    threads: int = 4,
    processes: int = 1,
    on_progress: Callable[[float], None] | None = None,
) -> LogProbs:
    """Log-probabilities for a 16 kHz mono WAV, computed in chunks with a little context on each
    side so chunk edges are not cut mid-syllable (same method as eval/poc/compute_logits.py).

    `processes` > 1 shares the chunks among that many worker processes with `threads` torch threads
    each (2026-12-01: 3 × 8 on the production server's 24 hardware threads is 1.65 × as fast as one
    process with 10, with the same output — app/align/bench.py). Falls back to this process when the
    pool cannot start (a Celery prefork child may not have children: run the align worker with
    --pool=solo).

    ALIGN_MODEL=fake:silent hears nothing (every item is NOT_FOUND and needs a manual range): the
    Fake for end-to-end tests and machines without PyTorch."""
    if model_id == FAKE_SILENT:
        return silent(wav)
    import soundfile as sf

    audio, sr = sf.read(str(wav), dtype="float32")
    if sr != SAMPLE_RATE:
        raise ValueError(f"정렬용 오디오는 16 kHz여야 합니다 ({sr} Hz)")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    step, ctx = int(chunk_seconds * sr), int(context_seconds * sr)
    spans = chunk_spans(len(audio), step, ctx)
    outs = None
    if processes > 1:
        outs = _run_in_pool(model_id, processes, threads, [audio[lo:hi] for _, lo, hi in spans], on_progress)
    if outs is None:
        outs = _run_here(model_id, threads, [audio[lo:hi] for _, lo, hi in spans], on_progress)
    processor = load_processor(model_id)
    parts: list[np.ndarray] = []
    for (i, lo, hi), lp in zip(spans, outs, strict=True):
        fps = lp.shape[0] / ((hi - lo) / sr)
        a0 = int(round((i - lo) / sr * fps))
        a1 = a0 + int(round(min(step, len(audio) - i) / sr * fps))
        parts.append(lp[a0:a1])
    lpz = np.concatenate(parts) if parts else np.zeros((0, 1), dtype=np.float32)
    vocab = [k for k, _ in sorted(processor.tokenizer.get_vocab().items(), key=lambda kv: kv[1])]
    frame_sec = len(audio) / sr / max(1, lpz.shape[0])
    return LogProbs(
        lpz=lpz,
        frame_sec=frame_sec,
        offset=0.0,
        vocab=vocab,
        blank=processor.tokenizer.pad_token_id,
        method=METHOD_VERSION,
    )
