"""Where the thumbnails step spends its time, on a few clips of a job (run on the server).

    sudo docker compose exec -T worker-media python -m app.thumbnails.bench <job id> <clip id> [<clip id> ...]

(or, before this file is deployed, piped in: ... python - <job id> <clip id> ... < bench.py)

For each clip: the candidates as the step makes them now, counting the frame extractions (each is
its own ffmpeg run that decodes the original from COARSE seconds before the frame), then the same
with less decoding before each frame. Prints the time, the number of extractions, and whether the
chosen frames stay the same. Writes nothing to the job (frames go to /tmp).
"""

from __future__ import annotations

import argparse
import shutil
import time
from pathlib import Path

from sqlalchemy import select

from app.core.db import session_scope
from app.media import seek
from app.media.ffmpeg import ProbeResult
from app.models import Clip, Job
from app.storage import JobFiles

from app.thumbnails import candidates as cand
from app.thumbnails.service import clip_ranges


def run(src: Path, probe: ProbeResult, r, cuts: list[float], coarse: float, work: Path) -> tuple[float, int, list]:
    shutil.rmtree(work, ignore_errors=True)
    calls = 0
    real = cand.extract_frame

    def counting(*a, **kw):
        nonlocal calls
        calls += 1
        return real(*a, **kw)

    cand.extract_frame = counting
    old = seek.COARSE
    seek.COARSE = coarse
    try:
        started = time.monotonic()
        picked = cand.choose(src, probe, r.kind, r.start, r.end, cuts, r.lead_end, work, 6, 12)
        return time.monotonic() - started, calls, picked
    finally:
        cand.extract_frame = real
        seek.COARSE = old


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job", type=int)
    ap.add_argument("clips", type=int, nargs="+", help="clip ids (the number at the end of the editor URL)")
    ap.add_argument("--coarse", type=float, nargs="+", default=[seek.COARSE, 1.0, 0.5])
    args = ap.parse_args()

    files = JobFiles(args.job)
    probe = ProbeResult.model_validate_json(files.probe.read_text())
    from app.align.service import load_signals

    cuts, _ = load_signals(files.scenes, files.silences)
    with session_scope() as s:
        src = Path(s.get(Job, args.job).source_path)
        ranges = clip_ranges(s, args.job, args.clips)
        names = {c.id: c.rundown_item.item_no for c in s.scalars(select(Clip).where(Clip.id.in_(args.clips)))}
    print(f"job {args.job}: {probe.width}x{probe.height} {'interlaced' if probe.interlaced else 'progressive'} "
          f"{probe.fps:.2f} fps · {src.name}")
    print(f"{'clip':>5} {'item':>4} {'kind':<6} {'len s':>6} {'coarse':>6} {'seconds':>8} {'frames':>6}  first pick / same top 3")
    for r in ranges:
        ref = None
        for coarse in args.coarse:
            secs, calls, picked = run(src, probe, r, cuts, coarse, Path(f"/tmp/thumbbench/{r.clip_id}-{coarse}"))
            times = [round(c.time, 2) for c in picked[:3]]
            same = "" if ref is None else ("same" if times == ref else f"differs (was {ref})")
            ref = ref or times
            print(f"{r.clip_id:>5} {names.get(r.clip_id, '?'):>4} {r.kind:<6} {r.end - r.start:6.1f} {coarse:6.1f} "
                  f"{secs:8.1f} {calls:6d}  {times} {same}")
    shutil.rmtree("/tmp/thumbbench", ignore_errors=True)


if __name__ == "__main__":
    main()
