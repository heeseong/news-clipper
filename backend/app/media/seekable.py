"""Make a recording without a usable seek index seekable (2026-12-04).

An MXF whose index table is broken or empty (seen on the server: job 16, 12-01 뉴스투데이, a file
without its footer) still decodes from the start, so the proxy, cut detection and alignment audio
are right, but FFmpeg seeks in it by guessing a byte position from the bit rate: the frame it
lands on was 50+ frames off over a minute in a synthetic test, and tens of seconds off on the
server (thumbnails of a brief showed another brief). Thumbnails, the "use this frame" button and
the final render all seek in the original.

Remuxing the streams as they are (`-c copy`) is not enough: without the index the demuxer also
does not know the display order of MPEG-2 B-frames, and the copied timestamps were up to 3
frames off. The video is copied through an elementary stream instead (the parser numbers the
frames in display order) and muxed with the audio into a MOV, which seeks to within one frame of
what decoding the MXF from the start gives. Nothing is re-encoded.

    python -m app.media.seekable <job id>     # fix a job that was processed before this existed
"""

from __future__ import annotations

import logging
import subprocess
import threading
from collections import deque
from pathlib import Path

from .ffmpeg import FfmpegError, ProbeResult, run_ffmpeg

log = logging.getLogger(__name__)

BROKEN_INDEX = "broken or empty index"


def needs_rewrap(path: Path, probe: ProbeResult, timeout: float | None = 120) -> bool:
    """True for an MXF that FFmpeg cannot seek in by its index (it says so when asked to seek)."""
    if "mxf" not in probe.format_name:
        return False
    mid = max(0.0, probe.duration / 2)
    stderr = run_ffmpeg(
        [
            "-v",
            "verbose",
            "-ss",
            f"{mid:.3f}",
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            "-f",
            "null",
            "-",
        ],
        timeout=timeout,
    )
    return BROKEN_INDEX in stderr


def rewrap(src: Path, out: Path, probe: ProbeResult, timeout: float | None = None) -> None:
    """Copy the first video stream and every audio stream of `src` into a MOV at `out`."""
    part = out.with_name(f"{out.stem}.part{out.suffix}")
    demux = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(src),
             "-map", "0:v:0", "-c", "copy", "-f", "mpeg2video", "-"]  # fmt: skip
    mux = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
           "-framerate", probe.fps_rational, "-fflags", "+genpts", "-f", "mpegvideo", "-i", "-",
           "-i", str(src), "-map", "0:v:0", "-map", "1:a?", "-c", "copy", "-f", "mov", str(part)]  # fmt: skip
    if probe.video_codec != "mpeg2video":
        # Other codecs: plain stream copy (no elementary-stream round trip).
        run_ffmpeg(["-i", str(src), "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-f", "mov", str(part)],
                   timeout=timeout)  # fmt: skip
        part.replace(out)
        return
    try:
        first = subprocess.Popen(demux, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        second = subprocess.Popen(mux, stdin=first.stdout, stderr=subprocess.PIPE)
    except FileNotFoundError as e:
        raise FfmpegError("ffmpeg is not installed on the server") from e
    assert first.stdout is not None
    first.stdout.close()  # the second process owns the pipe now
    tails: list[deque[bytes]] = [deque(maxlen=20), deque(maxlen=20)]

    def drain(proc: subprocess.Popen, tail: deque[bytes]) -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            tail.append(line)

    readers = [
        threading.Thread(target=drain, args=(p, t), daemon=True)
        for p, t in zip((first, second), tails, strict=True)
    ]
    for r in readers:
        r.start()
    try:
        second.wait(timeout=timeout)
        first.wait(timeout=60)
    except subprocess.TimeoutExpired as e:
        first.kill()
        second.kill()
        part.unlink(missing_ok=True)
        raise FfmpegError(f"ffmpeg timed out after {timeout:.0f}s") from e
    for r in readers:
        r.join(timeout=5)
    if first.returncode != 0 or second.returncode != 0:
        part.unlink(missing_ok=True)
        detail = b"".join(tails[0]) + b"".join(tails[1])
        raise FfmpegError(
            f"rewrap failed (exit {first.returncode}/{second.returncode})", second.returncode,
            detail.decode(errors="replace"),
        )  # fmt: skip
    part.replace(out)


def make_seekable(job_id: int, timeout: float | None = None) -> bool:
    """Rewrap the job's original when it cannot be seeked in; point the job at the new file and
    delete the old one. Returns True when it did. Readers that already opened the old file keep
    reading it (it is only unlinked)."""
    from app.core.db import session_scope
    from app.media.ffmpeg import probe as ffprobe
    from app.models import Job
    from app.storage import JobFiles

    files = JobFiles(job_id)
    with session_scope() as session:
        job = session.get(Job, job_id)
        if job is None or not job.source_path:
            return False
        src = Path(job.source_path)
    p = ProbeResult.model_validate_json(files.probe.read_text())
    if not src.exists() or not needs_rewrap(src, p):
        return False
    out = files.source("mov")
    if out == src:
        return False
    log.info("rewrapping a source without a seek index", extra={"job_id": job_id, "source": src.name})
    rewrap(src, out, p, timeout=timeout)
    new = ffprobe(out)
    files.probe.write_text(new.model_dump_json(indent=1))
    with session_scope() as session:
        job = session.get(Job, job_id)
        job.source_path = str(out)
        warnings = list(job.warnings or [])
        note = "원본(MXF)에 탐색 색인이 없어 다시 감쌌습니다 (영상·음성 그대로, MOV)"
        if note not in warnings:
            job.warnings = [*warnings, note]
    src.unlink(missing_ok=True)
    log.info("source rewrapped", extra={"job_id": job_id, "source": out.name, "duration": new.duration})
    return True


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("job", type=int)
    a = ap.parse_args()
    print("rewrapped" if make_seekable(a.job) else "nothing to do (the source can be seeked in)")


if __name__ == "__main__":
    main()
