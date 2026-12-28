"""Regression: an unfinished or partly graded assessment must not be reported as a pass.

Reproduces the ticket: answer 1 of 5 questions, let it be graded 9.0, then read
/assessment/{id}/summary (via `_summary`, the single scoring path the endpoint uses).
Before the fix, `overall_pass` was derived from the average of only the graded answers
and `done` was hardcoded True, so a 1/5-answered session showed overall_pass=true,
done=true. Both must stay unresolved (None / False) until every seeded question has
been answered AND graded.
"""
from app.db.models import AssessmentSession
from app.db.session import SessionLocal, init_db
from app.services import assessment_service as asv


def _session():
    init_db()
    return SessionLocal()


def _stub_grade_for(scores):
    it = iter(scores)

    def _stub(prompt, expected, key_points, answer):
        score = float(next(it))
        return {
            "score": score,
            "rating": asv._rating_band(score),
            "passed": score >= asv.PASS_THRESHOLD,
            "reason": "stub",
            "required_covered": [], "important_covered": [],
            "important_missed": [], "optional_missed": [], "technical_errors": [],
        }

    return _stub


def test_one_of_five_answered_and_graded_is_not_a_pass(monkeypatch):
    s = _session()
    start = asv.start_session(s, "Backend Engineer", candidate_name="Hangup Hank")
    s.commit()
    sid = start["session_id"]
    total = start["total_questions"]
    assert total >= 2, "need more than one question to reproduce a partial attempt"

    monkeypatch.setattr(asv, "_grade", _stub_grade_for([9.0]))

    res = asv.grade_answer(s, session_id=sid, transcript="only answer")
    s.commit()
    asv.grade_pending_answer(res["_answer_id"])
    s.expire_all()

    row = s.get(AssessmentSession, sid)
    summary = asv._summary(s, row, asv.get_questions(s, row.role))

    assert summary["answered"] == 1
    assert summary["total"] == total
    assert summary["overall_score"] == 9.0
    assert summary["overall_pass"] is None
    assert summary["done"] is False


def test_all_answered_but_one_not_graded_is_not_a_pass(monkeypatch):
    s = _session()
    start = asv.start_session(s, "Backend Engineer", candidate_name="Straggler Sam")
    s.commit()
    sid = start["session_id"]
    total = start["total_questions"]

    scores = [9.0] * (total - 1)
    monkeypatch.setattr(asv, "_grade", _stub_grade_for(scores))

    answer_ids = []
    for i in range(total):
        r = asv.grade_answer(s, session_id=sid, transcript=f"answer {i}")
        s.commit()
        answer_ids.append(r["_answer_id"])

    # Grade every answer except the last one, so one stays ungraded.
    for aid in answer_ids[:-1]:
        asv.grade_pending_answer(aid)
    s.expire_all()

    row = s.get(AssessmentSession, sid)
    summary = asv._summary(s, row, asv.get_questions(s, row.role))

    assert summary["answered"] == total
    assert summary["overall_score"] == 9.0           # average of only graded rows
    assert summary["overall_pass"] is None
    assert summary["done"] is False
    assert row.completed_at is None


def test_full_pass_still_reports_true_once_everything_is_graded(monkeypatch):
    s = _session()
    start = asv.start_session(s, "Backend Engineer", candidate_name="Complete Cara")
    s.commit()
    sid = start["session_id"]
    total = start["total_questions"]

    monkeypatch.setattr(asv, "_grade", _stub_grade_for([9.0] * total))

    answer_ids = []
    for i in range(total):
        r = asv.grade_answer(s, session_id=sid, transcript=f"answer {i}")
        s.commit()
        answer_ids.append(r["_answer_id"])
    for aid in answer_ids:
        asv.grade_pending_answer(aid)
    s.expire_all()

    row = s.get(AssessmentSession, sid)
    summary = asv._summary(s, row, asv.get_questions(s, row.role))

    assert summary["overall_pass"] is True
    assert summary["done"] is True
    assert row.completed_at is not None
