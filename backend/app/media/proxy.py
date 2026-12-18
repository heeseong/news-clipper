"""Proxy video, thumbnail sprite and waveform (spec 5.2, plan 1.5)."""

from __future__ import annotations

import json
import math
from array import array
from pathlib import Path

from .analysis import DEINTERLACE, scene_filter, write_scenes
from .ffmpeg import ProbeResult, ProgressFn, run_ffmpeg

SPRITE_THUMB_WIDTH = 160
SPRITE_COLUMNS = 10
WAVEFORM_RATE = 10  # peaks per second


def _part(path: Path) -> Path:
    """Write to a temporary name first so a half-written file never looks finished."""
    return path.with_name(f"{path.stem}.part{path.suffix}")


def needs_deinterlace(probe: ProbeResult, height: int, always: bool = False) -> bool:
    """Deinterlace the proxy decode when `always` (the default, setting `PROXY_DEINTERLACE`), or
    otherwise only when the picture is not shrunk at least by half.

    Skipping yadif on 1080i -> 360 cut the proxy step's CPU time by 37% with the same 27/27 scene
    cuts on the server (2026-12-04, `app.media.bench`), but the review proxy of job 12 (11-24) then
    showed several pictures blended over each other at transitions (items 2 and 5, job 11 with
    yadif clean), so it is on again by default.
    """
    return probe.interlaced and (always or probe.height < 2 * height)


def proxy_video_filter(probe: ProbeResult, height: int, always_deinterlace: bool = True) -> str:
    filters = [DEINTERLACE] if needs_deinterlace(probe, height, always_deinterlace) else []
    filters += _scale_filters(probe, height)
    return ",".join(filters)


def _scale_filters(probe: ProbeResult, height: int) -> list[str]:
    filters = []
    if probe.height > height:
        filters.append(f"scale=-2:{height}")
    else:
        filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    filters.append("format=yuv420p")
    return filters


def sprite_layout(probe: ProbeResult) -> dict:
    """One thumbnail per second, SPRITE_COLUMNS per row, aspect ratio of the original."""
    count = max(1, math.ceil(probe.duration))
    return {
        "interval": 1,
        "count": count,
        "columns": SPRITE_COLUMNS,
        "rows": math.ceil(count / SPRITE_COLUMNS),
        "width": SPRITE_THUMB_WIDTH,
        "height": max(2, round(SPRITE_THUMB_WIDTH * probe.height / probe.width / 2) * 2),
    }


# Scene detection on an interlaced source looks at the top field only: as good as yadif for cuts
# (server bench, job 10: 27/27 cuts the same) for a fraction of the cost (2026-12-18).
SCENE_FIELD = "field=type=top"


def make_proxy(
    src: Path,
    out: Path,
    probe: ProbeResult,
    *,
    audio_order: int | None,
    height: int = 360,
    crf: int = 28,
    preset: str = "veryfast",
    always_deinterlace: bool = True,
    scenes_out: Path | None = None,
    scene_threshold: float = 0.1,
    sprite_out: Path | None = None,
    sprite_info_out: Path | None = None,
    timeout: float | None = None,
    on_progress: ProgressFn | None = None,
) -> dict | None:
    """360p H.264 (by default), GOP 1 s, AAC 128k, faststart. Same frame rate as the source and
    PTS starting at 0, so a time on the proxy is the same time on the original.

    The source is decoded once and feeds, each through its own filter chain:
    - the proxy (deinterlaced, see `needs_deinterlace`),
    - scene cut detection when `scenes_out` is given (returns the scenes data); an interlaced
      source is reduced to its top field first (`SCENE_FIELD`),
    - the thumbnail sprite when `sprite_out` is given, taken from the original frames rather
      than the low-resolution proxy.

    Separate chains, not one `split` graph: with FFmpeg 7 the frames for a slower output of a
    split graph queue up without limit (2026-12-18, Windows test PC with 12 GB for Docker: the
    proxy encode lagged and ffmpeg was killed at 11 GB; 90 s of 1080i: 1 GB vs 0.15 GB). Each
    chain fed by the decoder is throttled by its own output.
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    gop = max(1, round(probe.fps))
    meta = scenes_out.with_suffix(".txt") if scenes_out else None
    sprite = sprite_layout(probe) if sprite_out else None
    head = [DEINTERLACE] if needs_deinterlace(probe, height, always_deinterlace) else []

    args = ["-i", str(src), "-map", "0:v:0", "-filter:v", ",".join(head + _scale_filters(probe, height))]
    if audio_order is not None:
        args += ["-map", f"0:a:{audio_order}", "-c:a", "aac", "-b:a", "128k", "-ac", "2"]
    args += [
        "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
        "-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
        "-r", probe.fps_rational, "-fps_mode", "cfr",
        "-movflags", "+faststart",
        "-map_metadata", "-1",
        str(_part(out)),
    ]  # fmt: skip
    if sprite_out is not None and sprite is not None:
        sprite_out.parent.mkdir(parents=True, exist_ok=True)
        chain = f"fps=1,scale={sprite['width']}:{sprite['height']},tile={sprite['columns']}x{sprite['rows']}"
        args += ["-map", "0:v:0", "-filter:v", chain, "-frames:v", "1", "-q:v", "5", "-update", "1",
                 str(_part(sprite_out))]  # fmt: skip
    if meta is not None:
        meta.parent.mkdir(parents=True, exist_ok=True)
        field = [SCENE_FIELD] if probe.interlaced else []
        args += [
            "-map",
            "0:v:0",
            "-filter:v",
            ",".join(field + [scene_filter(scene_threshold, meta)]),
            "-f",
            "null",
            "-",
        ]
    run_ffmpeg(args, duration=probe.duration, on_progress=on_progress, timeout=timeout)
    _part(out).replace(out)
    if sprite_out is not None and sprite is not None:
        _part(sprite_out).replace(sprite_out)
        if sprite_info_out is not None:
            sprite_info_out.write_text(json.dumps(sprite))
    if scenes_out is not None and meta is not None:
        return write_scenes(meta, scenes_out, probe, scene_threshold)
    return None


def make_waveform(proxy: Path, out: Path, has_audio: bool, timeout: float | None = None) -> dict:
    """Peak amplitude (0..1) per 1/WAVEFORM_RATE second, for the review timeline."""
    peaks: list[float] = []
    if has_audio:
        raw = out.with_suffix(".raw")
        sample_rate = 8000
        run_ffmpeg(
            ["-i", str(proxy), "-map", "0:a:0", "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", str(raw)],
            timeout=timeout,
        )
        samples = array("h")
        samples.frombytes(raw.read_bytes())
        raw.unlink()
        step = sample_rate // WAVEFORM_RATE
        for i in range(0, len(samples), step):
            chunk = samples[i : i + step]
            peak = max(max(chunk), -min(chunk))
            peaks.append(round(peak / 32768, 3))
    data = {"rate": WAVEFORM_RATE, "peaks": peaks}
    out.write_text(json.dumps(data, separators=(",", ":")))
    return data
