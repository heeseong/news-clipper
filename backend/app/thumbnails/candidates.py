"""Thumbnail candidates (spec 5.7, plan 4.4).

Frames are taken from the original (not the proxy) just after each scene cut inside the clip and at
even intervals, then scored:

- sharpness: variance of the Laplacian (log scale, relative to the sharpest frame of the clip)
- exposure: mid-grey brightness and some contrast score higher; near-black and flat frames lose
- face: a clearly visible face (YuNet) scores higher
- anchor shot: frames in the anchor's part of the clip lose (report pictures are preferred)
- caption (briefs only): a straight brief's thumbnail is a frame of the footage that shows the
  on-air caption (the title super at the bottom), so frames with one score much higher. Found by
  text-like strokes and a horizontal bar edge in the bottom band (no OCR)

The best frame of each shot comes first, so the top candidates are different pictures.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from app.media.analysis import DEINTERLACE
from app.media.ffmpeg import ProbeResult, run_ffmpeg
from app.media.seek import window

WIDTH, HEIGHT = 1280, 720
AFTER_CUT = 0.5  # seconds after a cut (past blended cut frames)
NEAR_CUT = 0.15  # frames this close to a cut may be blends
MIN_GAP = 0.25  # candidate times closer than this are the same frame
FACE_MODEL = Path(__file__).parent / "models" / "face_detection_yunet_2023mar.onnx"

WEIGHTS = {"sharpness": 0.45, "exposure": 0.25, "face": 0.3, "anchor": -0.6, "dark": -1.0, "caption": 0.0}
WEIGHTS_BY_KIND = {"report": WEIGHTS, "brief": WEIGHTS | {"face": 0.15, "caption": 1.0}}
CAPTION_BAND = (0.70, 0.95)  # where the on-air title caption sits (share of the height)


def caption_score(gray: np.ndarray) -> float:
    """0..1: how much the bottom band looks like a caption bar with text over the picture."""
    import cv2

    h = gray.shape[0]
    band = gray[int(h * CAPTION_BAND[0]) : int(h * CAPTION_BAND[1])]
    mid = gray[int(h * 0.35) : int(h * 0.65)]
    gx_band = np.abs(cv2.Sobel(band, cv2.CV_32F, 1, 0, ksize=3))
    gx_mid = np.abs(cv2.Sobel(mid, cv2.CV_32F, 1, 0, ksize=3))
    gy_band = np.abs(cv2.Sobel(band, cv2.CV_32F, 0, 1, ksize=3))
    # Text: many sharp vertical strokes in the band, more than in the picture above it.
    text = float(np.clip(((gx_band > 120).mean() - (gx_mid > 120).mean()) * 6, 0, 1))
    # Bar: a horizontal edge across most of the width (the caption box's top or bottom).
    border = float(np.clip((gy_band > 80).mean(axis=1).max() / 0.6, 0, 1))
    return round(text * (0.4 + 0.6 * border), 3)


# The on-air title caption (2026-12-01, 11-30 뉴스데스크 HD): a white plate across the bottom with
# dark text, its top ~12 rows (of 720) plain white, right of it the sign-language inset. Checked on
# 71 HD frames: every title caption has the plate, no frame without one does (the edge/stroke score
# above took grass, a field and the inset for text: 1.0 on frames with no caption).
PLATE_X = (0.03, 0.70)  # left of the sign-language inset
PLATE_ROWS = (0.74, 0.97)
PLATE_WHITE = 215  # grey level of the plate
PLATE_ROW_SHARE = 0.85  # a plate row: this share of the row is white
PLATE_MIN_ROWS = 0.012  # of the height (9 rows at 720)
PLATE_HEIGHT = 0.13  # plate with its text (94 rows at 720)
PLATE_TEXT = (0.02, 0.5)  # share of dark (text) pixels in the plate


def title_plate(gray: np.ndarray) -> bool:
    """The title caption's white plate with dark text in the bottom band (full-resolution grey)."""
    h, w = gray.shape
    x0, x1 = int(w * PLATE_X[0]), int(w * PLATE_X[1])
    top, bottom = int(h * PLATE_ROWS[0]), int(h * PLATE_ROWS[1])
    white = (gray[top:bottom, x0:x1] > PLATE_WHITE).mean(axis=1) > PLATE_ROW_SHARE
    need = max(2, round(h * PLATE_MIN_ROWS))
    run = 0
    for i, is_white in enumerate(white):
        run = run + 1 if is_white else 0
        if run == need:
            r0 = top + i - need + 1
            plate = gray[r0 : r0 + int(h * PLATE_HEIGHT), x0:x1]
            text = float((plate < 100).mean())
            if PLATE_TEXT[0] <= text <= PLATE_TEXT[1]:
                return True
    return False


@dataclass
class Candidate:
    time: float
    shot: int  # index of the shot (between cuts) inside the clip
    in_anchor: bool
    path: Path | None = None
    score: float = 0.0
    details: dict[str, float] = field(default_factory=dict)


def anchor_end_for(
    kind: str, start: float, end: float, cuts: list[float], lead_end: float | None
) -> float:
    """End of the anchor's part of the clip.

    A report: the lead (its last sentence), extended to a cut close by (the report starts on a cut).
    A brief: the first shot (the anchor reads the rest over pictures, if any)."""
    inner = [c for c in cuts if start + 0.5 < c < end]
    if kind == "report" and lead_end is not None:
        near = [c for c in inner if abs(c - lead_end) <= 2.0]
        return min(near, key=lambda c: abs(c - lead_end)) if near else lead_end
    return inner[0] if inner else end


def candidate_times(
    start: float, end: float, cuts: list[float], anchor_end: float, samples: int = 12
) -> list[Candidate]:
    inner = sorted(c for c in cuts if start < c < end)
    edges = [start, *inner, end]

    def shot_of(t: float) -> int:
        return sum(1 for c in inner if c <= t)

    times = []
    for a, b in zip(edges, edges[1:], strict=False):
        if b - a >= 2 * NEAR_CUT:
            times.append(a + min(AFTER_CUT, (b - a) / 2))
    span = end - start
    times += [start + (i + 0.5) * span / samples for i in range(samples)]
    out: list[Candidate] = []
    for t in sorted(times):
        if any(abs(t - c) < NEAR_CUT for c in inner):
            continue
        if out and t - out[-1].time < MIN_GAP:
            continue
        out.append(Candidate(round(t, 3), shot_of(t), t < anchor_end))
    return out


# Seconds decoded before a candidate frame (app/media/seek.py COARSE is 3 for exact render starts).
# 2026-12-02, production server (HD MXF): 3 → 0.5 s made candidates 30 % faster with the same picks.
CANDIDATE_LEAD = 0.5
CANDIDATE_WORKERS = 6  # frames extracted at once (the step runs alone after alignment)
SCAN_BATCH = 20  # brief scan frames decoded per ffmpeg run


def _fit() -> list[str]:
    return [
        "scale=trunc(iw*sar/2)*2:ih",
        "setsar=1",
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease",
        f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2",
    ]


def frame_filter(probe: ProbeResult) -> str:
    """Square pixels, fit in 1280x720 and pad (4:3 or odd sizes get bars)."""
    return ",".join(([DEINTERLACE] if probe.interlaced else []) + _fit())


def extract_frames(src: Path, probe: ProbeResult, t0: float, step: float, count: int, out_dir: Path,
                   timeout: float = 300) -> list[tuple[float, Path]]:
    """The frames on screen at t0, t0 + step, … (`count` of them) from one decode of the original.

    Same frames as extract_frame at each time: the first frame whose pts is past `time - 1 frame`
    (the one on screen at `time`). Deinterlaced before picking, so each frame is deinterlaced
    with its real neighbours as in extract_frame."""
    out_dir.mkdir(parents=True, exist_ok=True)
    frame = 1 / probe.fps if probe.fps else 0.04
    w = window(src, probe, t0, coarse=CANDIDATE_LEAD)
    first = probe.start_time + t0 - frame + 0.001
    trim = f"trim=start={first:.6f}"  # original timestamps (-copyts), not reset: `t` below is absolute
    pick = f"select='gte(t\\,{first:.6f}+{step:.6f}*selected_n)'"
    chain = [trim, *([DEINTERLACE] if probe.interlaced else []), pick, *_fit()]
    pattern = out_dir / "s%03d.jpg"
    for old in out_dir.glob("s*.jpg"):
        old.unlink()
    run_ffmpeg(
        [*w.input_args, "-map", "0:v:0", "-vf", ",".join(chain), "-fps_mode", "passthrough",
         "-frames:v", str(count), "-q:v", "2", str(pattern)],
        timeout=timeout,
    )  # fmt: skip
    return [(round(t0 + k * step, 3), out_dir / f"s{k + 1:03d}.jpg") for k in range(count)
            if (out_dir / f"s{k + 1:03d}.jpg").exists()]


def extract_frame(src: Path, probe: ProbeResult, t: float, out: Path, timeout: float = 120,
                  lead: float | None = None) -> Path:
    """The frame of the original on screen at `t` seconds from the file start (app/media/seek.py:
    the same frames the final render starts on). `lead`: seconds decoded before it (default: the
    render's COARSE; candidates use CANDIDATE_LEAD)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    w = window(src, probe, t, coarse=lead)
    run_ffmpeg(
        [*w.input_args, "-map", "0:v:0", "-vf", f"{w.video_trim},{frame_filter(probe)}",
         "-frames:v", "1", "-q:v", "2", str(out)],
        timeout=timeout,
    )  # fmt: skip
    if not out.exists():
        raise FileNotFoundError(f"no frame at {t:.3f}s")
    return out


class FaceDetector:
    def __init__(self) -> None:
        import cv2

        self._detector = cv2.FaceDetectorYN.create(str(FACE_MODEL), "", (640, 360), 0.8)

    def largest_face(self, bgr: np.ndarray) -> float:
        """Share of the frame covered by the largest face (0 when none)."""
        import cv2

        small = cv2.resize(bgr, (640, 360))
        self._detector.setInputSize((640, 360))
        _, faces = self._detector.detect(small)
        if faces is None or len(faces) == 0:
            return 0.0
        return float(max(f[2] * f[3] for f in faces) / (640 * 360))


def measure(path: Path, faces: FaceDetector | None) -> dict[str, float]:
    import cv2

    bgr = cv2.imread(str(path))
    if bgr is None:
        raise ValueError(f"cannot read {path}")
    # Ignore letterbox / pillarbox bars.
    gray_full = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    rows = np.where(gray_full.max(axis=1) > 16)[0]
    cols = np.where(gray_full.max(axis=0) > 16)[0]
    if len(rows) and len(cols):
        bgr = bgr[rows[0] : rows[-1] + 1, cols[0] : cols[-1] + 1]
    full = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(full, (320, 180))
    # The plate decides; the stroke score alone stays below CAPTION_ON (it only orders candidates).
    caption = 1.0 if title_plate(full) else round(min(caption_score(gray), 1.0) * 0.45, 3)
    return {
        "laplacian": float(cv2.Laplacian(gray, cv2.CV_64F).var()),
        "brightness": float(gray.mean()),
        "contrast": float(gray.std()),
        "face_area": faces.largest_face(bgr) if faces else 0.0,
        "caption": caption,
    }


def score(candidates: list[Candidate], measures: list[dict[str, float]], kind: str = "report") -> None:
    weights = WEIGHTS_BY_KIND.get(kind, WEIGHTS)
    top = max((math.log1p(m["laplacian"]) for m in measures), default=0.0) or 1.0
    for c, m in zip(candidates, measures, strict=True):
        sharp = math.log1p(m["laplacian"]) / top
        exposure = max(0.0, 1 - abs(m["brightness"] - 120) / 120) * min(1.0, m["contrast"] / 40)
        face = min(1.0, m["face_area"] / 0.04) if m["face_area"] else 0.0
        dark = 1.0 if m["brightness"] < 20 or m["contrast"] < 8 else 0.0
        parts = {"sharpness": sharp, "exposure": exposure, "face": face, "anchor": float(c.in_anchor), "dark": dark,
                 "caption": m.get("caption", 0.0)}  # fmt: skip
        c.score = round(sum(weights[k] * v for k, v in parts.items()), 4)
        c.details = {k: round(v, 3) for k, v in parts.items()} | {
            k: round(v, 2) for k, v in m.items() if k != "caption"
        }


def pick(candidates: list[Candidate], n: int) -> list[Candidate]:
    """The best frame of each shot first (by score), then the remaining frames by score."""
    ranked = sorted(candidates, key=lambda c: -c.score)
    firsts, rest, seen = [], [], set()
    for c in ranked:
        (rest if c.shot in seen else firsts).append(c)
        seen.add(c.shot)
    return (firsts + rest)[:n]


def find_candidates(
    src: Path,
    probe: ProbeResult,
    times: list[Candidate],
    work_dir: Path,
    n: int = 6,
    *,
    kind: str = "report",
    detect_faces: bool = True,
    threads: int = CANDIDATE_WORKERS,
    on_progress: Callable[[float], None] | None = None,
) -> list[Candidate]:
    """Extract and score every candidate frame; returns the best `n` (frames in `work_dir`)."""
    work_dir.mkdir(parents=True, exist_ok=True)
    for i, c in enumerate(times):
        c.path = work_dir / f"f{i:03d}.jpg"
    done = 0

    def grab(c: Candidate) -> None:
        nonlocal done
        extract_frame(src, probe, c.time, c.path, lead=CANDIDATE_LEAD)
        done += 1
        if on_progress:
            on_progress(done / max(1, len(times)))

    with ThreadPoolExecutor(max_workers=threads) as pool:
        list(pool.map(grab, times))
    faces = FaceDetector() if detect_faces and FACE_MODEL.exists() else None
    measures = [measure(c.path, faces) for c in times]
    score(times, measures, kind)
    return pick(times, n)


CAPTION_ON = 0.5  # caption score that counts as "the caption is on screen"
SCAN_STEP = 0.5
SCAN_SECONDS = 30.0  # a brief's anchor shot plus the caption's appearance fit in this
CAPTION_SETTLE = 0.5  # after the caption appears (it may still be fading or sliding in); = SCAN_STEP
# Mean absolute difference (0..255, blurred 64x36 grey, upper 65% of the picture) from the first
# frame of the clip above which the anchor shot is over. 11-16 뉴스데스크: anchor shot 0–2,
# footage 23–100 (the cut to footage is often a dissolve that scene detection misses).
ANCHOR_DIFF = 15.0


def _anchor_view(path: Path) -> np.ndarray:
    import cv2

    gray = cv2.cvtColor(cv2.imread(str(path)), cv2.COLOR_BGR2GRAY)
    rows = np.where(gray.max(axis=1) > 16)[0]
    cols = np.where(gray.max(axis=0) > 16)[0]
    if len(rows) and len(cols):
        gray = gray[rows[0] : rows[-1] + 1, cols[0] : cols[-1] + 1]
    small = cv2.GaussianBlur(cv2.resize(gray, (64, 36)), (3, 3), 0).astype(np.float32)
    return small[:23]  # leave out the caption band and the sign-language inset


@dataclass
class BriefScan:
    footage_start: float | None  # when the picture stops being the anchor shot
    first_caption: Candidate | None


def scan_brief(src: Path, probe: ProbeResult, start: float, end: float, work_dir: Path) -> BriefScan:
    """A brief's thumbnail (2026-11-20, user decision): the first frame after the anchor shot on
    which the on-air title caption has come up.

    Every SCAN_STEP seconds from the clip start: the anchor shot is over when the picture differs
    from the first frame (ANCHOR_DIFF; captions on the anchor shot, e.g. a quote, are therefore
    ignored); then the first frame with a caption, taken CAPTION_SETTLE seconds later if the
    caption is still there."""
    work_dir.mkdir(parents=True, exist_ok=True)
    stop = min(end - NEAR_CUT, start + SCAN_SECONDS)
    t0 = start + AFTER_CUT
    if t0 >= stop:
        return BriefScan(None, None)
    # Frames every SCAN_STEP from t0, decoded SCAN_BATCH at a time (one ffmpeg run per batch instead
    # of one per frame, 2026-12-02). The frame after the last scanned one may be needed to let the
    # caption settle (CAPTION_SETTLE == SCAN_STEP), so it is allowed up to end - NEAR_CUT.
    last = end - NEAR_CUT
    n_total = int((min(stop + CAPTION_SETTLE, last) - t0) / SCAN_STEP - 1e-9) + 1
    frames: list[tuple[float, Path]] = []

    def frame_at(k: int) -> tuple[float, Path] | None:
        while k >= len(frames):
            got = len(frames)
            if got >= n_total:
                return None
            batch = extract_frames(src, probe, t0 + got * SCAN_STEP, SCAN_STEP, min(SCAN_BATCH, n_total - got),
                                   work_dir / f"b{got:03d}")
            if not batch:
                return None
            frames.extend((round(t0 + (got + j) * SCAN_STEP, 3), p) for j, (_, p) in enumerate(batch))
        return frames[k]

    first = frame_at(0)
    if first is None:
        return BriefScan(None, None)
    ref = _anchor_view(first[1])
    footage_start = None
    k = 1
    while (f := frame_at(k)) is not None and f[0] < stop:
        t, path = f
        if footage_start is None:
            if float(np.abs(_anchor_view(path) - ref).mean()) < ANCHOR_DIFF:
                k += 1
                continue
            footage_start = round(t, 3)
        m = measure(path, None)
        if m["caption"] >= CAPTION_ON:
            nxt = frame_at(k + 1)
            if nxt is not None and nxt[0] < last:
                ms = measure(nxt[1], None)
                if ms["caption"] >= CAPTION_ON:
                    t, path, m = nxt[0], nxt[1], ms
            c = Candidate(round(t, 3), -1, False, path)
            c.details = {"rule": 1.0, "caption": m["caption"]} | {
                k: round(v, 2) for k, v in m.items() if k != "caption"
            }
            return BriefScan(footage_start, c)
        k += 1
    return BriefScan(footage_start, None)


def choose(
    src: Path,
    probe: ProbeResult,
    kind: str,
    start: float,
    end: float,
    cuts: list[float],
    lead_end: float | None,
    work_dir: Path,
    n: int = 6,
    samples: int = 12,
    on_progress: Callable[[float], None] | None = None,
) -> list[Candidate]:
    """The candidates of one clip, best first (frames in `work_dir`).

    A report: the best frames by score. A brief: the first footage frame with the on-air title
    caption (scan_brief), then the best frames by score as alternatives."""
    anchor_end = anchor_end_for(kind, start, end, cuts, lead_end)
    scan = scan_brief(src, probe, start, end, work_dir / "scan") if kind == "brief" else None
    if scan and scan.footage_start is not None:
        anchor_end = scan.footage_start  # the change of picture, also when the cut is a dissolve
    times = candidate_times(start, end, cuts, anchor_end, samples)
    picked = find_candidates(src, probe, times, work_dir, n, kind=kind, on_progress=on_progress)
    if not scan or scan.first_caption is None:
        return picked
    first = scan.first_caption
    first.score = max((c.score for c in picked), default=0.0)  # shown first; the score is for display
    return [first] + [c for c in picked if abs(c.time - first.time) >= MIN_GAP][: n - 1]
