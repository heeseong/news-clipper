"""Deleting a job (2026-12-01, user request): its database rows and every file under jobs/{id}.

Refused while the job or one of its clips is being worked on, and while a clip has a video on a
channel (or on its way there): the remote video must be cancelled first (게시 현황), so a delete never
leaves an orphaned YouTube video behind. The deletion is written to the audit log.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    AuditLog,
    Clip,
    ClipStatus,
    Job,
    JobStatus,
    PublishStatus,
    PublishTask,
    StepStatus,
    User,
)
from app.storage import job_dir

log = logging.getLogger(__name__)

BUSY_JOB = (JobStatus.UPLOADING, JobStatus.PROCESSING, JobStatus.ALIGNING, JobStatus.GENERATING)
BUSY_STEP = (StepStatus.QUEUED, StepStatus.RUNNING, StepStatus.RETRYING)
BUSY_CLIP = (ClipStatus.RENDERING,)
# A task in these states may have (or be about to have) a video on the platform.
DONE_TASK = (PublishStatus.FAILED, PublishStatus.CANCELLED)


class JobDeleteError(Exception):
    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class DeletedJob:
    job_id: int
    clips: int
    freed_bytes: int


def blockers(session: Session, job: Job) -> list[str]:
    """Why the job cannot be deleted now (empty: it can)."""
    out = []
    if job.status in BUSY_JOB or any(s.status in BUSY_STEP for s in job.steps):
        out.append("작업을 처리하는 중입니다. 끝나거나 실패한 뒤 지울 수 있습니다")
    clips = session.scalars(select(Clip).where(Clip.job_id == job.id)).all()
    rendering = [c.rundown_item.item_no for c in clips if c.status in BUSY_CLIP]
    if rendering:
        out.append(f"렌더 중인 클립이 있습니다: {', '.join(map(str, sorted(rendering)))}번")
    tasks = session.scalars(
        select(PublishTask).join(Clip, PublishTask.clip_id == Clip.id).where(Clip.job_id == job.id)
    ).all()
    live = sorted(
        {t.clip_id for t in tasks if t.status not in DONE_TASK or (t.remote_id and t.status != PublishStatus.CANCELLED)}
    )
    if live:
        nos = sorted(c.rundown_item.item_no for c in clips if c.id in live)
        out.append(
            f"채널에 올렸거나 올리는 중인 클립이 있습니다: {', '.join(map(str, nos))}번. "
            "게시 현황에서 업로드를 취소한 뒤 지워 주세요"
        )
    return out


def _size(path) -> int:
    if not path.exists():
        return 0
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def delete_job(session: Session, job_id: int, user: User) -> DeletedJob:
    """Delete the job's rows (clips, cue sheet, steps, metadata, thumbnails, publish tasks cascade)
    and its files. Commits."""
    job = session.get(Job, job_id)
    if job is None:
        raise JobDeleteError("작업을 찾을 수 없습니다", 404)
    problems = blockers(session, job)
    if problems:
        raise JobDeleteError(" · ".join(problems))
    n_clips = len(session.scalars(select(Clip.id).where(Clip.job_id == job_id)).all())
    folder = job_dir(job_id)
    freed = _size(folder)
    session.add(
        AuditLog(
            user_id=user.id,
            entity="job",
            entity_id=job_id,
            job_id=job_id,
            action="delete",
            diff={
                "source_name": [job.source_name, None],
                "broadcast_date": [str(job.broadcast_date) if job.broadcast_date else None, None],
                "program": [job.program.name if job.program else None, None],
                "clips": [n_clips, 0],
            },
        )
    )
    session.delete(job)  # the database cascades to the cue sheet, clips and everything under them
    session.commit()
    shutil.rmtree(folder, ignore_errors=True)
    log.info("job deleted", extra={"job_id": job_id, "clips": n_clips, "freed_bytes": freed, "by": user.name})
    return DeletedJob(job_id, n_clips, freed)
