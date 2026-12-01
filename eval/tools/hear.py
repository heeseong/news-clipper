"""What the alignment model heard in part of a job's recording (run on the server).

Prints, per slice of a few seconds, the loudness of the alignment audio and the greedy CTC
transcript of the cached log-probabilities. Use it when items are NOT_FOUND or squeezed together:
it shows whether speech is there at all and roughly what was said, without moving any video
off the server. Only text comes out.

    cd /opt/news-clipper
    sudo docker compose exec -T worker-align python - JOB_ID FROM_SEC [TO_SEC] [SLICE_SEC] < eval/tools/hear.py

Reads /data/storage/jobs/<id>/analysis/logprobs.npz and audio/align.wav (STORAGE_ROOT).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import numpy as np


def main() -> None:
    args = sys.argv[1:]
    if len(args) < 2:
        sys.exit("usage: hear.py JOB_ID FROM_SEC [TO_SEC] [SLICE_SEC]")
    job = int(args[0])
    t0 = float(args[1])
    t1 = float(args[2]) if len(args) > 2 else None
    step = float(args[3]) if len(args) > 3 else 5.0
    root = Path(os.environ.get("STORAGE_ROOT", "/data/storage")) / "jobs" / str(job)

    z = np.load(root / "analysis" / "logprobs.npz")
    lpz, frame_sec = z["lpz"], float(z["frame_sec"])
    offset, blank = float(z["offset_sec"]), int(z["pad_id"])
    vocab = [str(v) for v in z["vocab"]]
    lp_end = offset + lpz.shape[0] * frame_sec

    audio, sr = None, 16000
    wav = root / "audio" / "align.wav"
    try:  # 16-bit PCM written by ffmpeg (media/analysis.py)
        import wave

        with wave.open(str(wav)) as w:
            sr, ch = w.getframerate(), w.getnchannels()
            pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
        audio = pcm.reshape(-1, ch).mean(axis=1)
    except Exception as e:  # noqa: BLE001 - diagnostics only
        print(f"(align.wav not read: {e})")

    wav_end = len(audio) / sr if audio is not None else float("nan")
    print(f"job {job}: logprobs {lpz.shape[0]} frames x {frame_sec * 1000:.2f} ms = {offset:.2f}..{lp_end:.2f} s, "
          f"align.wav {wav_end:.2f} s")
    t1 = min(t1 or lp_end, lp_end)

    t = t0
    while t < t1:
        u = min(t + step, t1)
        f0, f1 = int((t - offset) / frame_sec), int((u - offset) / frame_sec)
        ids = lpz[max(0, f0) : max(0, f1)].argmax(axis=1)
        out, prev = [], None
        for k in ids:
            if k != blank and k != prev:
                out.append(" " if vocab[k] == "|" else vocab[k])
            prev = k
        text = "".join(out).strip()
        speech = float((ids != blank).mean()) if len(ids) else 0.0
        level = ""
        if audio is not None:
            seg = audio[int(t * sr) : int(u * sr)]
            rms = float(np.sqrt(np.mean(seg**2))) if len(seg) else 0.0
            level = f"{20 * np.log10(rms + 1e-9):6.1f} dB"
        print(f"{int(t // 60):02d}:{t % 60:05.2f} {level} non-blank {speech:4.0%} | {text}")
        t = u


main()
