"""Where the thumbnails step spends its time, on a few clips of a job (run on the server).

    sudo docker compose exec -T worker-media python -m app.thumbnails.bench <job id> <clip or item no> ...

(or, before this file is deployed, piped in: ... python - <job id> <clip or item no> ... < bench.py)

For each clip the candidates are made twice: "before" imitates the step until 2026-12-02 (3 s
decoded before each frame, 4 frames at once, the brief scan one ffmpeg run per frame), "now" is the
current step. Prints the time, the number of ffmpeg runs, and whether the chosen frames are the
same. Writes nothing to the job (frames go to /tmp).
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

SETUPS = {
    "before": {"CANDIDATE_LEAD": seek.COARSE, "CANDIDATE_WORKERS": 4, "SCAN_BATCH": 1},
    "now": {},
}


def run(src: Path, probe: ProbeResult, r, cuts: list[float], setup: dict, work: Path) -> tuple[float, int, list]:
    shutil.rmtree(work, ignore_errors=True)
    calls = 0
    real_one, real_many = cand.extract_frame, cand.extract_frames

    def one(*a, **kw):
        nonlocal calls
        calls += 1
        return real_one(*a, **kw)

    def many(*a, **kw):
        nonlocal calls
        calls += 1
        return real_many(*a, **kw)

    saved = {k: getattr(cand, k) for k in setup}
    workers = cand.find_candidates.__kwdefaults__["threads"]
    cand.extract_frame, cand.extract_frames = one, many
    for k, v in setup.items():
        setattr(cand, k, v)
    if "CANDIDATE_WORKERS" in setup:
        cand.find_candidates.__kwdefaults__["threads"] = setup["CANDIDATE_WORKERS"]
    try:
        started = time.monotonic()
        picked = cand.choose(src, probe, r.kind, r.start, r.end, cuts, r.lead_end, work, 6, 12)
        return time.monotonic() - started, calls, picked
    finally:
        cand.extract_frame, cand.extract_frames = real_one, real_many
        for k, v in saved.items():
            setattr(cand, k, v)
        cand.find_candidates.__kwdefaults__["threads"] = workers


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job", type=int)
    ap.add_argument("clips", type=int, nargs="+",
                    help="clip ids (the number at the end of the editor URL) or item numbers of this job")
    args = ap.parse_args()

    files = JobFiles(args.job)
    probe = ProbeResult.model_validate_json(files.probe.read_text())
    from app.align.service import load_signals

    cuts, _ = load_signals(files.scenes, files.silences)
    with session_scope() as s:
        src = Path(s.get(Job, args.job).source_path)
        clips = s.scalars(select(Clip).where(Clip.job_id == args.job)).all()
        by_id = {c.id: c for c in clips}
        by_item = {c.rundown_item.item_no: c for c in clips}
        chosen = [by_id.get(n) or by_item.get(n) for n in args.clips]
        missing = [n for n, c in zip(args.clips, chosen, strict=True) if c is None]
        if missing:
            raise SystemExit(f"job {args.job} has no clip or item {missing}")
        ids = [c.id for c in chosen]
        ranges = clip_ranges(s, args.job, ids)
        names = {c.id: c.rundown_item.item_no for c in chosen}
        if len(ranges) < len(ids):
            print("(clips without a range are left out)")
    print(f"job {args.job}: {probe.width}x{probe.height} {'interlaced' if probe.interlaced else 'progressive'} "
          f"{probe.fps:.2f} fps · {src.name}")
    print(f"{'clip':>5} {'item':>4} {'kind':<6} {'len s':>6} {'setup':<7} {'seconds':>8} {'ffmpeg':>6}  first pick / same top 3")
    totals = {name: 0.0 for name in SETUPS}
    for r in ranges:
        ref = None
        for name, setup in SETUPS.items():
            secs, calls, picked = run(src, probe, r, cuts, setup, Path(f"/tmp/thumbbench/{r.clip_id}-{name}"))
            totals[name] += secs
            times = [round(c.time, 2) for c in picked[:3]]
            same = "" if ref is None else ("same" if times == ref else f"differs (was {ref})")
            ref = ref or times
            print(f"{r.clip_id:>5} {names.get(r.clip_id, '?'):>4} {r.kind:<6} {r.end - r.start:6.1f} {name:<7} "
                  f"{secs:8.1f} {calls:6d}  {times} {same}")
    print("total: " + ", ".join(f"{k} {v:.1f} s" for k, v in totals.items()))
    shutil.rmtree("/tmp/thumbbench", ignore_errors=True)


if __name__ == "__main__":
    main()
