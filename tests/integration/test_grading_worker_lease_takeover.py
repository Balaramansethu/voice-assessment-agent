"""Regression test: a grading worker must not finish a job whose lease another worker
already took over while it was grading (lease not renewed, no ownership re-check).
Run inside the api container:
    docker compose exec api pytest tests/integration/test_grading_worker_lease_takeover.py
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.db.models import AssessmentAnswer, GradingJob
from app.db.session import SessionLocal, init_db
from app.services import assessment_service as asv
from app.worker import grading_worker

_RUN_ID = os.urandom(4).hex()


def _session():
    init_db()
    return SessionLocal()


def _grade_result(score: float, reason: str) -> dict:
    return {
        "score": score,
        "rating": asv._rating_band(score),
        "passed": score >= asv.PASS_THRESHOLD,
        "reason": reason,
        "required_covered": [], "important_covered": [],
        "important_missed": [], "optional_missed": [], "technical_errors": [],
    }


def test_belated_grade_from_a_reclaimed_lease_does_not_overwrite_the_new_owners_save():
    """Reproduces the ticket: worker A claims the job, its lease expires while its
    (slow) grading call is still in flight, worker B reclaims and grades it first.
    When A's grading call finally returns, A must not overwrite B's completed grade."""
    s = _session()
    start = asv.start_session(s, "Backend Engineer", candidate_name=f"Takeover {_RUN_ID}")
    s.commit()
    sid = start["session_id"]

    res = asv.grade_answer(s, session_id=sid, transcript="an answer")
    s.commit()
    answer_id = res["_answer_id"]
    job_id = s.scalar(select(GradingJob.id).where(GradingJob.answer_id == answer_id))

    # Worker A claims the job.
    s2 = _session()
    j = s2.get(GradingJob, job_id)
    j.status = "RUNNING"
    j.lease_owner = "worker-A"
    j.lease_expires_at = datetime.now(timezone.utc) + timedelta(seconds=60)
    s2.commit()
    s2.close()

    import app.services.assessment_service as asv_module
    old_grade = asv_module._grade
    calls = {"n": 0}

    def _stub(prompt, expected, key_points, answer):
        calls["n"] += 1
        if calls["n"] == 1:
            # Worker A's lease expires mid-call; worker B reclaims and grades it first.
            s3 = _session()
            j3 = s3.get(GradingJob, job_id)
            j3.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            s3.commit()
            s3.close()

            grading_worker.reclaim_stale_leases()
            claimed = grading_worker.claim_batch(limit=1000)
            assert job_id in claimed, "worker B must be able to reclaim the stale lease"
            grading_worker.process_job(job_id)

            # Worker A's own (now stale) grade, returned only after B already finished.
            return _grade_result(3.0, "stale-worker-A-result")
        return _grade_result(9.0, "worker-B-result")

    asv_module._grade = _stub

    try:
        grading_worker.process_job(job_id)

        s.expire_all()
        job = s.get(GradingJob, job_id)
        answer = s.get(AssessmentAnswer, answer_id)

        assert job.status == "COMPLETE", f"worker B's completion must stand, got {job.status}"
        assert answer.score == 9.0, "worker A's stale grade must not overwrite worker B's save"
        assert answer.reason == "worker-B-result"
    finally:
        asv_module._grade = old_grade


def test_lease_still_owned_after_grading_completes_normally():
    """No takeover happened: the owning worker's grade must still be saved."""
    s = _session()
    start = asv.start_session(s, "Backend Engineer", candidate_name=f"NoTakeover {_RUN_ID}")
    s.commit()
    sid = start["session_id"]

    res = asv.grade_answer(s, session_id=sid, transcript="an answer")
    s.commit()
    answer_id = res["_answer_id"]
    job_id = s.scalar(select(GradingJob.id).where(GradingJob.answer_id == answer_id))

    s2 = _session()
    j = s2.get(GradingJob, job_id)
    j.status = "RUNNING"
    j.lease_owner = "worker-A"
    j.lease_expires_at = datetime.now(timezone.utc) + timedelta(seconds=60)
    s2.commit()
    s2.close()

    import app.services.assessment_service as asv_module
    old_grade = asv_module._grade
    asv_module._grade = lambda *a, **k: _grade_result(7.0, "worker-A-result")

    try:
        grading_worker.process_job(job_id)

        s.expire_all()
        job = s.get(GradingJob, job_id)
        answer = s.get(AssessmentAnswer, answer_id)

        assert job.status == "COMPLETE"
        assert answer.score == 7.0
        assert answer.reason == "worker-A-result"
    finally:
        asv_module._grade = old_grade
