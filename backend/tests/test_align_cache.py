"""The log-probs cache and computing it ahead of the align step (2026-12-01)."""

from __future__ import annotations

import os
import time
import wave

import pytest

from app.align import acoustic
from app.align import cache as align_cache
from app.storage import JobFiles
from tests.fixtures.logprobs import silent_logprobs


@pytest.fixture
def files(app_env) -> JobFiles:
    f = JobFiles(901)
    f.align_audio.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(f.align_audio), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * 16000 * 3)
    return f


@pytest.fixture
def computed(monkeypatch) -> list[str]:
    calls: list[str] = []

    def fake(wav, model_id, **kw):
        calls.append(str(wav))
        return silent_logprobs(3.0)

    monkeypatch.setattr(acoustic, "compute_logprobs", fake)
    return calls


def test_computed_once_then_cached(files, computed):
    lp = align_cache.get_logprobs(files)
    assert lp.method == acoustic.METHOD_VERSION and files.logprobs.exists()
    align_cache.get_logprobs(files)
    assert len(computed) == 1 and not align_cache.lock_path(files).exists()


def test_waits_for_a_computation_already_running(files, computed):
    """The align step finds the precompute still running: it waits for the cache, no second run."""
    lock = align_cache.lock_path(files)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("other")
    sleeps = []

    def other_worker_finishes(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            silent_logprobs(3.0).save(files.logprobs)
            lock.unlink()

    lp = align_cache.get_logprobs(files, sleep=other_worker_finishes)
    assert lp is not None and computed == [] and len(sleeps) == 3


def test_stale_lock_is_taken_over(files, computed):
    lock = align_cache.lock_path(files)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("dead worker")
    old = time.time() - align_cache.STALE_LOCK_SECONDS - 5
    os.utime(lock, (old, old))
    align_cache.get_logprobs(files, sleep=lambda s: pytest.fail("should not wait"))
    assert len(computed) == 1


def test_older_method_cache_is_recomputed(files, computed):
    stale = silent_logprobs(3.0)
    stale.method = 1
    stale.save(files.logprobs)
    assert align_cache.cached(files) is None
    align_cache.get_logprobs(files)
    assert len(computed) == 1


def test_deleted_job_leaves_no_cache(files, monkeypatch):
    def delete_while_computing(wav, model_id, **kw):
        files.align_audio.unlink()
        return silent_logprobs(3.0)

    monkeypatch.setattr(acoustic, "compute_logprobs", delete_while_computing)
    align_cache.get_logprobs(files)
    assert not files.logprobs.exists()


def test_precompute_task_tolerates_errors(files, monkeypatch):
    from app.pipeline.tasks import precompute_logprobs

    def broken(*a, **kw):
        raise acoustic.ModelUnavailable("no model")

    monkeypatch.setattr(acoustic, "compute_logprobs", broken)
    assert precompute_logprobs(901) == "failed"
    assert precompute_logprobs(999) == "no-audio"


def test_process_pool_falls_back_to_this_process(monkeypatch):
    """A Celery prefork child may not start processes: the chunks are computed here instead."""
    import concurrent.futures

    import numpy as np

    class Refusing:
        def __init__(self, *a, **kw):
            raise AssertionError("daemonic processes are not allowed to have children")

    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", Refusing)
    assert acoustic._run_in_pool("m", 3, 8, [np.zeros(10)], None) is None
    assert acoustic._pools == {}
