"""What deinterlacing costs the proxy step, on part of a job's original (run on the server).

    sudo docker compose exec -T worker-media python -m app.media.bench <job id> [--start 300] [--seconds 120]

Runs the proxy step's video graph (proxy + scene cut detection, as in `proxy.make_proxy`) on the
same stretch of the original three ways and prints the wall time, the ffmpeg CPU time, and the scene
cuts compared with the current way:

- yadif: the current graph (`analysis.DEINTERLACE` before the split)
- none:  no deinterlacing (interlaced frames scaled as they are)
- field: keep one field only (`field=top`, 540 lines for 1080i), a cheap deinterlace

Cuts are matched within one frame. Writes nothing to the job (outputs go to /tmp).
"""

from __future__ import annotations

import argparse
import re
import resource
import subprocess
import time
from pathlib import Path

from app.media.analysis import DEINTERLACE, SCENE_ANALYSIS_WIDTH
from app.media.ffmpeg import probe as ffprobe
from app.storage import JobFiles

HEADS = {"yadif": DEINTERLACE, "none": "", "field": "field=type=top"}
THRESHOLD = 0.1


def graph(head: str, height: int) -> str:
    prefix = f"{head}," if head else ""
    # The proxy keeps the display aspect (a single field halves the height).
    proxy = f"scale=trunc(ih*dar*{height}/ih/2)*2:{height}"
    scenes = f"scale={SCENE_ANALYSIS_WIDTH}:-2,select='gt(scene,{THRESHOLD})',metadata=print:file=/tmp/bench_scenes.txt"
    return f"[0:v:0]{prefix}split=2[p][s];[p]{proxy}[proxy];[s]{scenes}[scenes]"


def run(
    src: Path, start: float, seconds: float, head: str, fps: str, gop: int
) -> tuple[float, float, list[float]]:
    Path("/tmp/bench_scenes.txt").unlink(missing_ok=True)
    args = [
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{start}", "-t", f"{seconds}", "-i", str(src),
        "-filter_complex", graph(head, 360),
        "-map", "[proxy]", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
        "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0", "-r", fps, "-fps_mode", "cfr",
        "/tmp/bench_proxy.mp4",
        "-map", "[scenes]", "-f", "null", "-",
    ]  # fmt: skip
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    t0 = time.monotonic()
    subprocess.run(args, check=True)
    wall = time.monotonic() - t0
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)
    text = Path("/tmp/bench_scenes.txt").read_text() if Path("/tmp/bench_scenes.txt").exists() else ""
    cuts = [float(m) for m in re.findall(r"pts_time:([0-9.]+)", text)]
    return wall, cpu, cuts


def compare(ref: list[float], other: list[float], tol: float) -> tuple[int, list[float], list[float]]:
    missing = [c for c in ref if not any(abs(c - o) <= tol for o in other)]
    extra = [o for o in other if not any(abs(c - o) <= tol for c in ref)]
    return len(ref) - len(missing), missing, extra


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("job", type=int)
    ap.add_argument("--start", type=float, default=300)
    ap.add_argument("--seconds", type=float, default=120)
    a = ap.parse_args()

    srcs = sorted((JobFiles(a.job).dir / "source").glob("original.*"))
    if not srcs:
        raise SystemExit(f"job {a.job}: no original")
    src = srcs[0]
    p = ffprobe(src)
    print(
        f"{src.name}: {p.width}x{p.height} {p.fps_rational} interlaced={p.interlaced}, "
        f"{a.seconds:.0f} s from {a.start:.0f} s"
    )
    gop = max(1, round(p.fps))
    tol = 1.0 / p.fps + 1e-3
    results = {name: run(src, a.start, a.seconds, head, p.fps_rational, gop) for name, head in HEADS.items()}
    ref = results["yadif"][2]
    base_cpu = results["yadif"][1]
    for name, (wall, cpu, cuts) in results.items():
        line = f"{name:6s} wall {wall:6.1f} s  cpu {cpu:6.1f} s ({cpu / base_cpu:4.0%})  cuts {len(cuts)}"
        if name != "yadif":
            same, missing, extra = compare(ref, cuts, tol)
            line += f"  same {same}/{len(ref)}"
            if missing:
                line += f"  missing {[round(c, 2) for c in missing]}"
            if extra:
                line += f"  extra {[round(c, 2) for c in extra]}"
        print(line)


if __name__ == "__main__":
    main()
