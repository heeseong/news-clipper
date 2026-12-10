"""Step handlers for real jobs (dummy jobs use steps.dummy_handler).

Implemented:
- proxy: 360p proxy video, waveform (spec 5.2), and from the same decode of the original: the
  thumbnail sprite and scene cuts (spec 5.3). The source is decoded and deinterlaced once.
- analyze: alignment audio and silences (spec 5.3).
- newsroom: find the job's cue sheet, fetch its items and scripts, parse and store them (spec 5.4).
  No cue sheet yet → the step WAITs and the job becomes WAITING_RUNDOWN (spec 10).
- align: re-check the cue sheet edition, compute (or reuse) the acoustic model's log-probs, align
  the scripts and create DRAFT clips for the upload reports (spec 5.5).
- metadata: script-based title, description, tags and thumbnail text per clip, plus LLM candidates
  (spec 5.7). An LLM failure only warns.
- thumbnails: candidate frames from the original per clip, scored; the best is selected and gets
  the text overlay (spec 5.7).
Clips without a range (rejected alignment) are skipped by both until the reviewer sets one (M5).
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

from app.align import acoustic
from app.align import cache as align_cache
from app.align import service as aligning
from app.align.logprobs import LogProbs
from app.core.config import get_settings
from app.core.db import session_scope
from app.media import analysis, proxy, seekable
from app.media.ffmpeg import FfmpegError, ProbeResult
from app.metadata import service as metadata
from app.metadata.factory import get_llm_provider
from app.models import Job
from app.newsroom import service as newsroom
from app.newsroom.factory import get_provider
from app.newsroom.provider import NewsroomError, NewsroomUnavailable
from app.storage import JobFiles
from app.thumbnails import service as thumbnails

from .steps import RetryableStepError, StepContext, StepError, StepWaiting, register

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class JobSource:
    path: Path
    probe: ProbeResult
    audio_track: int | None  # program profile setting; None = default


def load_source(ctx: StepContext) -> JobSource:
    files = JobFiles(ctx.job_id)
    with session_scope() as session:
        job = session.get(Job, ctx.job_id)
        if job is None or not job.source_path:
            raise StepError("작업에 원본 영상이 없습니다")
        path = Path(job.source_path)
        audio_track = job.program.audio_track if job.program else None
    if not path.exists():
        raise StepError(f"원본 영상 파일이 없습니다: {path.name}")
    if not files.probe.exists():
        raise StepError("원본 영상 검사 결과(probe.json)가 없습니다")
    probe = ProbeResult.model_validate_json(files.probe.read_text())
    return JobSource(path, probe, audio_track)


def _scaled(report, start: float, end: float):
    """Map a sub-task's 0..1 progress onto [start, end] of the step."""
    return lambda f: report(start + (end - start) * f)


@register("proxy")
def proxy_step(ctx: StepContext) -> None:
    s = get_settings()
    src = load_source(ctx)
    files = JobFiles(ctx.job_id)
    audio_order = None
    if src.probe.audio:
        audio_order = src.audio_track if src.audio_track is not None else 0
        if audio_order >= len(src.probe.audio):
            raise StepError(f"오디오 트랙 {audio_order}이 없습니다 (트랙 {len(src.probe.audio)}개)")
    try:
        proxy.make_proxy(
            src.path,
            files.proxy,
            src.probe,
            audio_order=audio_order,
            height=s.proxy_height,
            crf=s.proxy_crf,
            preset=s.proxy_preset,
            always_deinterlace=s.proxy_deinterlace,
            scenes_out=files.scenes,
            scene_threshold=s.scene_threshold,
            sprite_out=files.sprite,
            sprite_info_out=files.sprite_info,
            timeout=s.ffmpeg_timeout_seconds,
            on_progress=_scaled(ctx.report, 0.0, 0.95),
        )
        proxy.make_waveform(
            files.proxy, files.waveform, has_audio=audio_order is not None, timeout=s.ffmpeg_timeout_seconds
        )
    except FfmpegError as e:
        raise StepError(str(e)) from e
    ctx.report(1.0)


@register("analyze")
def analyze_step(ctx: StepContext) -> None:
    s = get_settings()
    src = load_source(ctx)
    files = JobFiles(ctx.job_id)
    try:
        used = analysis.extract_align_audio(
            src.path,
            files.align_audio,
            src.probe,
            track=src.audio_track,
            timeout=s.ffmpeg_timeout_seconds,
            on_progress=_scaled(ctx.report, 0.0, 0.8),
        )
        silences = analysis.detect_silences(
            files.align_audio,
            files.silences,
            src.probe.duration,
            noise_db=s.silence_noise_db,
            min_seconds=s.silence_min_seconds,
            timeout=s.ffmpeg_timeout_seconds,
        )
    except FfmpegError as e:
        raise StepError(str(e)) from e
    if s.align_precompute:
        # Start the acoustic model now, while the proxy is still being made (app/align/cache.py).
        from .tasks import precompute_logprobs

        precompute_logprobs.apply_async(args=[ctx.job_id], queue="align")
    log.info(
        "analysis done",
        extra={
            "job_id": ctx.job_id,
            "audio": used,
            "silences": len(silences["silences"]),
        },
    )
    # Thumbnails and renders seek in the original: an MXF without a seek index is rewrapped now
    # (after the acoustic model started; the proxy step keeps reading the old file).
    try:
        seekable.make_seekable(ctx.job_id, timeout=s.ffmpeg_timeout_seconds)
    except FfmpegError as e:
        log.warning("rewrap failed", extra={"job_id": ctx.job_id, "error": str(e)})
        with session_scope() as session:
            job = session.get(Job, ctx.job_id)
            if job is not None:
                job.warnings = [*(job.warnings or []), f"원본 탐색 색인 문제를 고치지 못했습니다: {e}"]
    ctx.report(1.0)


@register("newsroom")
def newsroom_step(ctx: StepContext) -> None:
    with session_scope() as session:
        job = session.get(Job, ctx.job_id)
        if job is None:
            raise StepError("작업을 찾을 수 없습니다")
        if job.broadcast_date is None:
            raise StepError("방송일이 없어 큐시트를 찾을 수 없습니다")
        broadcast_date = job.broadcast_date
        program = newsroom.ProgramInfo.of(job.program)
        not_aired = newsroom.previous_not_aired(session, program, broadcast_date)
    cue_sheet_id = ctx.params.get("cue_sheet_id")
    try:
        fetched = newsroom.fetch(get_provider(), broadcast_date, program, cue_sheet_id, not_aired)
    except newsroom.RundownNotFound as e:
        raise StepWaiting(f"큐시트 대기: {e}") from e
    except NewsroomUnavailable as e:
        raise RetryableStepError(str(e)) from e
    except NewsroomError as e:
        raise StepError(str(e)) from e
    ctx.report(0.5)
    newsroom.write_files(ctx.job_id, fetched)
    with session_scope() as session:
        newsroom.store(session, session.get(Job, ctx.job_id), fetched)
    ctx.report(1.0)


def _recheck_edition(job_id: int) -> None:
    """Use the latest edition of the cue sheet (spec 5.4). A newsroom outage only warns."""
    with session_scope() as session:
        job = session.get(Job, job_id)
        rundown = aligning.job_rundown(session, job_id)
        if job is None or rundown is None or job.broadcast_date is None:
            return
        cue_sheet_id, edition = rundown.newsroom_rundown_id, rundown.edition
        broadcast_date, program = job.broadcast_date, newsroom.ProgramInfo.of(job.program)
        not_aired = newsroom.previous_not_aired(session, program, broadcast_date)
    try:
        provider = get_provider()
        if provider.get_rundown(cue_sheet_id).version == edition:
            return
        fetched = newsroom.fetch(provider, broadcast_date, program, cue_sheet_id, not_aired)
    except (NewsroomError, newsroom.RundownNotFound) as e:
        log.warning("cue sheet edition check failed", extra={"job_id": job_id, "error": str(e)})
        return
    newsroom.write_files(job_id, fetched)
    with session_scope() as session:
        newsroom.store(session, session.get(Job, job_id), fetched)
    log.info("cue sheet edition changed before alignment", extra={"job_id": job_id, "from": edition,
                                                                   "to": fetched.summary.version})


def load_logprobs(ctx: StepContext, files: JobFiles) -> LogProbs:
    """The cached log-probs (usually computed ahead by pipeline.precompute_logprobs), else computed now."""
    if not files.align_audio.exists():
        raise StepError("정렬용 오디오(align.wav)가 없습니다")
    try:
        return align_cache.get_logprobs(files, on_progress=_scaled(ctx.report, 0.05, 0.85))
    except acoustic.ModelUnavailable as e:
        raise StepError(str(e)) from e


@register("align")
def align_step(ctx: StepContext) -> None:
    _recheck_edition(ctx.job_id)
    ctx.report(0.05)
    files = JobFiles(ctx.job_id)
    with session_scope() as session:
        job = session.get(Job, ctx.job_id)
        rundown = aligning.job_rundown(session, ctx.job_id)
        if job is None or rundown is None:
            raise StepError("큐시트가 없어 정렬할 수 없습니다")
        items = aligning.align_items_from_db(list(rundown.items))
        fps = job.fps or 29.97
        pronunciations = dict(job.program.pronunciations or {}) if job.program else {}
    lp = load_logprobs(ctx, files)
    ctx.report(0.85)
    cuts, silences = aligning.load_signals(files.scenes, files.silences)
    result = aligning.plan_clips(lp, items, cuts, silences, fps, pronunciations)
    aligning.write_json(files.alignment, result)
    with session_scope() as session:
        job = session.get(Job, ctx.job_id)
        aligning.store_result(session, job, aligning.job_rundown(session, ctx.job_id), result)
    # New clips: their metadata and thumbnails are made again (clip ids may be reused).
    shutil.rmtree(files.clips_dir, ignore_errors=True)
    log.info(
        "alignment done",
        extra={
            "job_id": ctx.job_id,
            "clips": len(result.clips),
            "auto": sum(c.start is not None for c in result.clips),
            "warnings": result.warnings,
        },
    )
    ctx.report(1.0)


def _render_overlay(clip_id: int) -> None:
    with session_scope() as session:
        thumbnails.render_selected(session, clip_id)


@register("metadata")
def metadata_step(ctx: StepContext) -> None:
    provider = get_llm_provider()
    with session_scope() as session:
        clip_ids = metadata.clips_to_process(session, ctx.job_id)
    done = 0

    def stored(clip_id: int) -> None:
        nonlocal done
        _render_overlay(clip_id)  # after the commit (see thumbnails.service)
        done += 1
        ctx.report(done / len(clip_ids))

    metadata.generate_for_clips(clip_ids, provider, on_stored=stored)


@register("thumbnails")
def thumbnails_step(ctx: StepContext) -> None:
    s = get_settings()
    files = JobFiles(ctx.job_id)
    with session_scope() as session:
        thumbnails.remove_stale_dirs(session, ctx.job_id)
        ranges = thumbnails.clip_ranges(session, ctx.job_id)
    if not ranges:
        return
    src = load_source(ctx)
    cuts, _ = aligning.load_signals(files.scenes, files.silences)
    for i, r in enumerate(ranges):
        part = _scaled(ctx.report, i / len(ranges), (i + 1) / len(ranges))
        try:
            rows = thumbnails.make_candidates(
                ctx.job_id, r, src.path, src.probe, cuts,
                count=s.thumbnail_candidates, samples=s.thumbnail_samples, on_progress=part,
            )  # fmt: skip
        except FfmpegError as e:
            raise StepError(f"썸네일 후보를 만들지 못했습니다: {e}") from e
        with session_scope() as session:
            thumbnails.store(session, r.clip_id, rows)
        _render_overlay(r.clip_id)
