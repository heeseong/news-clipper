"""Speed of the acoustic model on this machine, and whether faster set-ups change its output.

Run in the align worker on a stretch of a job's alignment audio (nothing leaves the server; only
numbers are printed):

    sudo docker compose exec -T worker-align python -m app.align.bench 4 --start 300 --seconds 60

Variants (pick with --only, comma-separated):
  threads   one process, torch threads 2 … 12 / all cores           (the current set-up: ALIGN_THREADS)
  procs     2 / 3 / 4 / 6 processes sharing the chunks, cores ÷ processes threads each (12 cores: 2×6 … 6×2)
  int8      dynamic int8 quantization of the Linear layers (output changes a little). Without AVX2
            (Mac Pro 2013) the fbgemm/x86/onednn engines kill the process (Illegal instruction, exit 132)
  onnx      ONNX Runtime, if installed (pip install onnxruntime onnx in the container; not kept)

Every variant's log-probs are compared with the reference (one process, ALIGN_THREADS threads):
"argmax" is the share of frames whose most likely token is the same, "max diff" the largest change
of a log-probability. Thread and process variants should be identical up to rounding; int8 and ONNX
are not, so a faster one must also be checked on whole jobs (align again and compare the clips).
"""

from __future__ import annotations

import argparse
import os
import time
import wave
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path
from typing import Any

import numpy as np

from app.core.config import get_settings
from app.storage import JobFiles

from .acoustic import SAMPLE_RATE, chunk_spans, load_model


def read_audio(path: Path, start: float, seconds: float) -> np.ndarray:
    with wave.open(str(path)) as w:
        sr, ch = w.getframerate(), w.getnchannels()
        if sr != SAMPLE_RATE:
            raise SystemExit(f"align.wav is {sr} Hz, expected {SAMPLE_RATE}")
        w.setpos(min(w.getnframes(), int(start * sr)))
        pcm = np.frombuffer(w.readframes(int(seconds * sr)), dtype=np.int16).astype(np.float32) / 32768
    return pcm.reshape(-1, ch).mean(axis=1)


@dataclass
class Result:
    name: str
    seconds: float
    lpz: np.ndarray | None
    note: str = ""


def run_chunks(audio: np.ndarray, step: int, ctx: int, logits) -> np.ndarray:
    """Same chunking and frame selection as acoustic.compute_logprobs."""
    parts = []
    for i, lo, hi in chunk_spans(len(audio), step, ctx):
        lp = logits(audio[lo:hi])
        fps = lp.shape[0] / ((hi - lo) / SAMPLE_RATE)
        a0 = int(round((i - lo) / SAMPLE_RATE * fps))
        a1 = a0 + int(round(min(step, len(audio) - i) / SAMPLE_RATE * fps))
        parts.append(lp[a0:a1])
    return np.concatenate(parts)


def torch_logits(processor: Any, model: Any):
    import torch

    def logits(x: np.ndarray) -> np.ndarray:
        inp = processor(x, sampling_rate=SAMPLE_RATE, return_tensors="pt").input_values
        with torch.inference_mode():
            return torch.log_softmax(model(inp).logits[0], dim=-1).numpy()

    return logits


def timed(name: str, fn) -> Result:
    started = time.monotonic()
    try:
        lpz = fn()
    except Exception as e:  # noqa: BLE001 - report and go on with the other variants
        return Result(name, time.monotonic() - started, None, f"failed: {type(e).__name__}: {e}"[:160])
    return Result(name, time.monotonic() - started, lpz)


# --- several processes ---------------------------------------------------------------------------

_worker: dict[str, Any] = {}


def _init_worker(model_id: str, threads: int) -> None:
    import torch

    torch.set_num_threads(threads)
    processor, model = load_model(model_id)
    _worker["logits"] = torch_logits(processor, model)


def _worker_chunk(x: np.ndarray) -> np.ndarray:
    return _worker["logits"](x)


def _warm(_: int) -> int:
    time.sleep(0.5)  # every worker gets one, so all have loaded the model
    return os.getpid()


def run_procs(model_id: str, audio: np.ndarray, step: int, ctx: int, procs: int, threads: int) -> Result:
    with ProcessPoolExecutor(procs, mp_context=get_context("spawn"), initializer=_init_worker,
                             initargs=(model_id, threads)) as pool:
        list(pool.map(_warm, range(procs * 2)))  # model loading is not counted
        spans = chunk_spans(len(audio), step, ctx)
        started = time.monotonic()
        outs = list(pool.map(_worker_chunk, [audio[lo:hi] for _, lo, hi in spans]))
        seconds = time.monotonic() - started
    parts = []
    for (i, lo, hi), lp in zip(spans, outs, strict=True):
        fps = lp.shape[0] / ((hi - lo) / SAMPLE_RATE)
        a0 = int(round((i - lo) / SAMPLE_RATE * fps))
        a1 = a0 + int(round(min(step, len(audio) - i) / SAMPLE_RATE * fps))
        parts.append(lp[a0:a1])
    return Result(f"procs {procs}×{threads}", seconds, np.concatenate(parts))


# --- ONNX Runtime --------------------------------------------------------------------------------


def onnx_logits(processor: Any, model: Any, threads: int, path: Path):
    import onnxruntime as ort
    import torch

    if not path.exists():
        dummy = torch.zeros(1, SAMPLE_RATE * 5)
        torch.onnx.export(model, (dummy,), str(path), input_names=["input_values"], output_names=["logits"],
                          dynamic_axes={"input_values": {1: "samples"}, "logits": {1: "frames"}}, opset_version=17)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    sess = ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])

    def logits(x: np.ndarray) -> np.ndarray:
        inp = processor(x, sampling_rate=SAMPLE_RATE, return_tensors="np").input_values.astype(np.float32)
        out = sess.run(["logits"], {"input_values": inp})[0][0]
        out = out - out.max(axis=-1, keepdims=True)
        return out - np.log(np.exp(out).sum(axis=-1, keepdims=True))

    return logits


# --- main ----------------------------------------------------------------------------------------


def compare(ref: np.ndarray, other: np.ndarray) -> tuple[float, float]:
    n = min(len(ref), len(other))
    agree = float((ref[:n].argmax(axis=1) == other[:n].argmax(axis=1)).mean())
    return agree, float(np.abs(ref[:n] - other[:n]).max())


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job", type=int)
    ap.add_argument("--start", type=float, default=300.0, help="seconds into the recording")
    ap.add_argument("--seconds", type=float, default=60.0, help="length of the stretch")
    ap.add_argument("--only", default="threads,procs,int8,onnx")
    args = ap.parse_args()
    only = set(args.only.split(","))

    import torch

    s = get_settings()
    wav = JobFiles(args.job).align_audio
    if not wav.exists():
        raise SystemExit(f"no alignment audio: {wav}")
    audio = read_audio(wav, args.start, args.seconds)
    step, ctx = int(s.align_chunk_seconds * SAMPLE_RATE), SAMPLE_RATE
    cores = os.cpu_count() or 1
    print(f"audio {len(audio) / SAMPLE_RATE:.1f} s from {args.start:.0f} s · cores {cores} · "
          f"torch {torch.__version__} ({torch.backends.cpu.get_cpu_capability()}) · ALIGN_THREADS {s.align_threads}")

    started = time.monotonic()
    processor, model = load_model(s.align_model)
    print(f"model loaded in {time.monotonic() - started:.1f} s")
    logits = torch_logits(processor, model)
    torch.set_num_threads(s.align_threads)
    run_chunks(audio[: SAMPLE_RATE * 2], step, ctx, logits)  # warm-up
    ref = timed(f"reference: 1 process × {s.align_threads} threads", lambda: run_chunks(audio, step, ctx, logits))
    results = [ref]

    if "threads" in only:
        for t in sorted({2, 4, 6, 8, 10, 12, cores} - {s.align_threads}):
            if t > cores:
                continue
            torch.set_num_threads(t)
            results.append(timed(f"1 process × {t} threads", lambda: run_chunks(audio, step, ctx, logits)))
    if "procs" in only:
        for procs in (2, 3, 4, 6):
            if cores // procs >= 1:
                results.append(run_procs(s.align_model, audio, step, ctx, procs, cores // procs))
    if "int8" in only:
        engines = list(torch.backends.quantized.supported_engines)
        for engine in [e for e in ("fbgemm", "x86", "qnnpack", "onednn") if e in engines]:
            def quantized(engine=engine):
                torch.backends.quantized.engine = engine
                qmodel = torch.ao.quantization.quantize_dynamic(model, {torch.nn.Linear}, dtype=torch.qint8)
                torch.set_num_threads(s.align_threads)
                return run_chunks(audio, step, ctx, torch_logits(processor, qmodel))

            results.append(timed(f"int8 ({engine}) × {s.align_threads} threads", quantized))
    if "onnx" in only:
        try:
            import onnxruntime  # noqa: F401
        except ImportError:
            results.append(Result("onnx", 0.0, None, "skipped: pip install onnxruntime onnx (in the container)"))
        else:
            path = Path("/tmp/wav2vec2.onnx")
            for t in sorted({s.align_threads, cores}):
                try:  # export (first time) and session set-up are not counted
                    fn = onnx_logits(processor, model, t, path)
                    run_chunks(audio[: SAMPLE_RATE * 2], step, ctx, fn)  # warm-up
                except Exception as e:  # noqa: BLE001
                    results.append(Result(f"onnx × {t} threads", 0.0, None, f"failed: {type(e).__name__}: {e}"[:160]))
                    continue
                results.append(timed(f"onnx × {t} threads", lambda fn=fn: run_chunks(audio, step, ctx, fn)))

    print()
    print(f"{'variant':<34} {'seconds':>8} {'× realtime':>10} {'speed-up':>9} {'argmax':>8} {'max diff':>9}")
    for r in results:
        if r.lpz is None:
            print(f"{r.name:<34} {'—':>8}  {r.note}")
            continue
        agree, diff = compare(ref.lpz, r.lpz) if ref.lpz is not None else (float("nan"), float("nan"))
        print(f"{r.name:<34} {r.seconds:8.1f} {r.seconds / (len(audio) / SAMPLE_RATE):10.2f} "
              f"{ref.seconds / r.seconds:9.2f} {agree:8.2%} {diff:9.3f}")
    print("\n× realtime: seconds of computing per second of audio (lower is faster).")


if __name__ == "__main__":
    main()
