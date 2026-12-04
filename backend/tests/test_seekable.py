"""An MXF without a seek index is rewrapped so that seeking lands on the right frame (2026-12-04)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from app.core.db import session_scope
from app.media import seekable
from app.media.ffmpeg import probe
from app.models import Job, JobStatus
from app.storage import JobFiles

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
RATE = "30000/1001"


@pytest.fixture(scope="module")
def mxf(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """(an MXF with its index, the same file cut short: no footer, so no index)."""
    d = tmp_path_factory.mktemp("mxf")
    full = d / "full.mxf"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=320x240:r={RATE}:d=20",
         "-f", "lavfi", "-i", "sine=d=20:sample_rate=48000", "-filter_complex", "[1]asplit=2[a][b]",
         "-map", "0", "-map", "[a]", "-map", "[b]", "-c:v", "mpeg2video", "-b:v", "4M", "-flags", "+ilme+ildct",
         "-top", "1", "-g", "15", "-bf", "2", "-c:a", "pcm_s24le", str(full)],
        check=True,
    )  # fmt: skip
    cut = d / "cut.mxf"
    data = full.read_bytes()
    cut.write_bytes(data[: len(data) * 97 // 100])
    return full, cut


def frame_md5s(args: list[str]) -> list[str]:
    out = subprocess.run(
        ["ffmpeg", "-v", "error", *args, "-an", "-f", "framemd5", "-"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [line.split(",")[-1].strip() for line in out.splitlines() if line and not line.startswith("#")]


def test_needs_rewrap_only_without_an_index(mxf):
    full, cut = mxf
    assert not seekable.needs_rewrap(full, probe(full))
    assert seekable.needs_rewrap(cut, probe(cut))


def test_rewrapped_file_seeks_to_the_frame_decoding_from_the_start_gives(mxf, tmp_path):
    _, cut = mxf
    out = tmp_path / "cut.mov"
    seekable.rewrap(cut, out, probe(cut))
    p = probe(out)
    assert p.interlaced and p.fps_rational == RATE and len(p.audio) == 2
    order = {m: i for i, m in enumerate(frame_md5s(["-i", str(cut)]))}  # what the proxy sees
    for t in (0.5, 7.77, 12.0, 17.3):
        want = order[frame_md5s(["-i", str(cut), "-ss", str(t), "-frames:v", "1"])[0]]
        got = order[frame_md5s(["-ss", str(t), "-i", str(out), "-frames:v", "1"])[0]]
        assert abs(got - want) <= 1, (t, want, got)


def test_make_seekable_points_the_job_at_the_new_file(app_env, mxf):
    _, cut = mxf
    with session_scope() as s:
        job = Job(status=JobStatus.UPLOADED)
        s.add(job)
        s.flush()
        job_id = job.id
    files = JobFiles(job_id)
    src = files.source("mxf")
    src.parent.mkdir(parents=True)
    shutil.copy(cut, src)
    files.probe.write_text(probe(src).model_dump_json())
    with session_scope() as s:
        s.get(Job, job_id).source_path = str(src)

    assert seekable.make_seekable(job_id)
    with session_scope() as s:
        job = s.get(Job, job_id)
        assert job.source_path == str(files.source("mov"))
        assert any("색인" in w for w in job.warnings)
    assert not src.exists() and files.source("mov").exists()
    assert "mov" in probe(files.source("mov")).format_name
    assert "mov" in files.probe.read_text()
    assert not seekable.make_seekable(job_id)  # already seekable
