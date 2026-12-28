"""Issue #55: the server refuses step decisions on a referred question, and saves nothing when it does."""
from __future__ import annotations

import pytest
from sqlalchemy import func, select

from karma.marking.workspace import AUTO_MARK_ACTOR
from karma_web import autoscore, demo, processing, state
from karma_web.db import AuditRow, MachineScore, Operation, Region, make_engine, make_sessionmaker
from tests.test_auto_mark import FakeMarkingService, _result, _toggle
from tests.test_autoscore import _exam_with_checkable_q22, _Stub
from tests.test_web_api import H, client, op, ready_booklet, region, settings, step, upload_booklet, ws  # noqa: F401

REFERRED = "{} is referred: resolve the referral before marking it"
BOTH = "Q21: both OR options are attempted: rule which option is marked first"
SECOND = ("Q21: a decision on this draft would attempt both OR options, so nothing was saved. If the student attempted "
          "option B, draw its answer region by hand, then rule which option is marked")
CLEARS = ("Q22: saving a decision on this draft would clear the automatic marks and refer the question, so nothing was "
          "saved. Draw the answer region by hand, resolve the referral that creates, then mark the question")


def _saved(settings):
    """Everything a refused decision must leave alone."""
    with make_sessionmaker(make_engine(settings.db_url))() as s:
        counts = [s.scalar(select(func.count()).select_from(t)) for t in (Operation, Region, AuditRow)]
        drafts = [(m.id, m.status, m.decided_by) for m in s.scalars(select(MachineScore).order_by(MachineScore.id))]
    return counts, drafts


def _post(client, H, bid, q, action, **body):
    r = client.post(f"/api/booklets/{bid}/questions/{q}/{action}", headers=H["teacher"],
                    json={"op_id": op(), "expected_revision": ws(client, H, bid)["revisions"][q], **body})
    assert r.status_code == 200, r.text


def _decide(client, H, draft, decision="award"):
    return client.post(f"/api/machine-scores/{draft['id']}/decide", json={"decision": decision}, headers=H["teacher"])


def _drafted(client, H, monkeypatch):
    """A released booklet with machine drafts for Q21 (both OR options) and Q22; marking not started."""
    stub = _Stub()
    monkeypatch.setattr(processing, "_model", lambda st: (stub, ""))
    e = _exam_with_checkable_q22(client, H)
    client.post(f"/api/exams/{e['id']}/ai", json={"enabled": True, "authorisation_ref": "BOARD-AUTH-1", "confirm": True},
                headers=H["admin"])
    bid = upload_booklet(client, H, e["id"])["id"]
    client.post(f"/api/booklets/{bid}/pages/3/blank", headers=H["scanner"])
    assert client.post(f"/api/booklets/{bid}/release", headers=H["scanner"]).status_code == 200
    items = client.get(f"/api/booklets/{bid}/machine-review", headers=H["teacher"]).json()["items"]
    return bid, {(i["question_id"], i["option_id"], i["step_id"]): i for i in items}


def _draft_b(drafts):
    return next(i for (q, o, _), i in drafts.items() if (q, o) == ("Q21", "B"))


def _refused(response, message, settings, before):
    assert response.status_code == 409 and response.json()["detail"] == message, response.text
    assert _saved(settings) == before


def test_step_on_a_referred_question_is_refused_until_the_referral_is_resolved(client, H, settings):
    bid = ready_booklet(client, H)[1]["id"]
    assert region(client, H, bid, "Q22", "A", page=2).status_code == 200
    _post(client, H, bid, "Q22", "refer", reason="check again")
    before = _saved(settings)
    _refused(step(client, H, bid, "Q22", "A", "S1", "award"), REFERRED.format("Q22"), settings, before)
    assert ws(client, H, bid)["marks"] == []
    _post(client, H, bid, "Q22", "resolve", note="checked")
    assert step(client, H, bid, "Q22", "A", "S1", "award").status_code == 200


def test_step_with_both_or_options_is_refused_until_one_is_ruled(client, H, settings):
    bid = ready_booklet(client, H)[1]["id"]
    assert region(client, H, bid, "Q21", "A").status_code == 200
    assert step(client, H, bid, "Q21", "A", "A1", "award").status_code == 200
    assert region(client, H, bid, "Q21", "B", page=2).status_code == 200
    before = _saved(settings)
    _refused(step(client, H, bid, "Q21", "A", "A2", "award"), BOTH, settings, before)
    assert [m["step_id"] for m in ws(client, H, bid)["marks"]] == ["A1"]        # the earlier mark stays
    _post(client, H, bid, "Q21", "adjudicate-option", option_id="A", note="authority instruction: mark A")
    assert step(client, H, bid, "Q21", "A", "A2", "award").status_code == 200


def test_a_retried_step_is_still_acknowledged_after_a_referral(client, H, settings):
    bid = ready_booklet(client, H)[1]["id"]
    assert region(client, H, bid, "Q22", "A", page=2).status_code == 200
    rev, retried = ws(client, H, bid)["revisions"]["Q22"], op()
    assert step(client, H, bid, "Q22", "A", "S1", "award", op_id=retried, rev=rev).status_code == 200
    _post(client, H, bid, "Q22", "refer", reason="check again")
    before = _saved(settings)
    assert step(client, H, bid, "Q22", "A", "S1", "award", op_id=retried, rev=rev).status_code == 200
    assert _saved(settings)[0][:2] == before[0][:2]


def test_an_older_booklet_with_a_mark_on_a_referred_question_still_opens(client, H, monkeypatch):
    bid = ready_booklet(client, H)[1]["id"]
    assert region(client, H, bid, "Q22", "A", page=2).status_code == 200
    _post(client, H, bid, "Q22", "refer", reason="check again")
    with monkeypatch.context() as old:                                # save it as the server did before #55
        old.setattr(state, "refuse_referred", lambda *a, **kw: None)
        assert step(client, H, bid, "Q22", "A", "S1", "award").status_code == 200
    w = ws(client, H, bid)
    assert [m["step_id"] for m in w["marks"]] == ["S1"] and w["result"]["questions"]["Q22"]["state"] == "referred"


def test_accepting_a_draft_on_a_referred_question_saves_nothing(client, H, settings, monkeypatch):
    bid, drafts = _drafted(client, H, monkeypatch)
    assert client.post(f"/api/booklets/{bid}/start-marking", headers=H["teacher"]).status_code == 200
    _post(client, H, bid, "Q22", "refer", reason="check again")
    before = _saved(settings)
    _refused(_decide(client, H, drafts["Q22", "A", "S1"]), REFERRED.format("Q22"), settings, before)
    _post(client, H, bid, "Q22", "resolve", note="checked")
    assert _decide(client, H, drafts["Q22", "A", "S1"]).status_code == 200


def test_accepting_the_second_or_option_saves_nothing_and_the_hand_drawn_route_works(client, H, settings, monkeypatch):
    bid, drafts = _drafted(client, H, monkeypatch)
    a = next(i for (q, o, _), i in drafts.items() if (q, o) == ("Q21", "A"))
    b = _draft_b(drafts)
    assert _decide(client, H, a).status_code == 200
    before = _saved(settings)
    _refused(_decide(client, H, b), SECOND, settings, before)
    assert client.get("/api/audit", headers=H["admin"]).json()["verified"]
    assert ws(client, H, bid)["result"]["questions"]["Q21"]["state"] != "referred"

    assert region(client, H, bid, "Q21", "B", page=2).status_code == 200        # by hand, then the ruling
    before = _saved(settings)
    _refused(_decide(client, H, b), BOTH, settings, before)
    _post(client, H, bid, "Q21", "adjudicate-option", option_id="B", note="authority instruction: mark B")
    assert _decide(client, H, b).status_code == 200
    w = ws(client, H, bid)
    assert w["result"]["questions"]["Q21"]["option_id"] == "B"
    assert {m["option_id"] for m in w["marks"]} == {"A", "B"}
    drawn = next(r for r in w["regions"] if r["option_id"] == "B")
    assert client.post(f"/api/regions/{drawn['id']}/remove", json={"reason": "wrong box"},
                       headers=H["teacher"]).status_code == 200


def test_approve_confident_skips_referred_questions_and_marks_the_others(client, H, settings, monkeypatch):
    bid, drafts = _drafted(client, H, monkeypatch)
    a, b, q22 = next(i for (q, o, _), i in drafts.items() if (q, o) == ("Q21", "A")), _draft_b(drafts), \
        drafts["Q22", "A", "S1"]
    with make_sessionmaker(make_engine(settings.db_url))() as s:    # OR drafts are never confident by themselves
        for draft in (a, b):
            row = s.get(MachineScore, draft["id"])
            row.suggestion, row.needs_teacher = "award", False
        s.commit()
    assert client.post(f"/api/booklets/{bid}/start-marking", headers=H["teacher"]).status_code == 200
    _post(client, H, bid, "Q22", "refer", reason="check again")
    r = client.post(f"/api/booklets/{bid}/approve-confident", headers=H["teacher"])
    assert r.status_code == 200, r.text
    status = {i["id"]: i["status"] for i in r.json()["items"]}
    assert [status[a["id"]], status[b["id"]], status[q22["id"]]] == ["accepted", "open", "open"]
    w = ws(client, H, bid)
    assert [(m["question_id"], m["option_id"]) for m in w["marks"]] == [("Q21", "A")]
    assert [(g["question_id"], g["option_id"]) for g in w["regions"]] == [("Q21", "A")]


@pytest.mark.parametrize("route", ["decide", "approve-confident"])
def test_a_draft_that_would_clear_automatic_marks_saves_nothing(client, H, settings, monkeypatch, route):
    stub = _Stub()
    monkeypatch.setattr(processing, "_model", lambda st: (stub, ""))
    monkeypatch.setattr(autoscore, "marking_service", FakeMarkingService({"Q22": _result()}))
    e = _exam_with_checkable_q22(client, H)
    assert _toggle(client, H, e, True).status_code == 200
    client.post(f"/api/exams/{e['id']}/ai", json={"enabled": True, "authorisation_ref": "BOARD-AUTH-1", "confirm": True},
                headers=H["admin"])
    bid = upload_booklet(client, H, e["id"])["id"]
    base = f"/api/booklets/{bid}"
    client.post(f"{base}/pages/3/blank", headers=H["scanner"])
    assert client.post(f"{base}/release", headers=H["scanner"]).status_code == 200
    assert client.post(f"{base}/start-marking", headers=H["teacher"]).status_code == 200
    assert region(client, H, bid, "Q22", "A", page=1).status_code == 200
    assert {m["examiner"] for m in ws(client, H, bid)["marks"]} == {AUTO_MARK_ACTOR}

    # page 1 is withdrawn and scanned again: the automatic marks stay, resting on a page that is no longer current
    assert client.post(f"{base}/pages/1/withdraw", json={"revision": 1, "reason": "wrong image"},
                       headers=H["scanner"]).status_code == 200
    stub.order.clear()                                           # the stub now reads the new page 1
    r = client.post(f"{base}/pages/1/rescan", data={"reason": "fresh scan"}, headers=H["scanner"],
                    files={"file": ("p1.pdf", demo.booklet_pdf("BK0001", pages=1, seed=7))})
    assert r.status_code == 200, r.text
    assert client.post(f"{base}/release", headers=H["scanner"]).status_code == 200
    items = client.post(f"{base}/auto-score", headers=H["teacher"]).json()["items"]
    draft = next(i for i in items if (i["question_id"], i["step_id"]) == ("Q22", "S1"))
    assert draft["revision"] == 2 and not draft["needs_teacher"]

    before, marks = _saved(settings), ws(client, H, bid)["marks"]
    if route == "decide":
        _refused(_decide(client, H, draft), CLEARS, settings, before)
    else:
        assert client.post(f"{base}/approve-confident", headers=H["teacher"]).status_code == 200
        assert _saved(settings) == before
    w = ws(client, H, bid)
    assert w["marks"] == marks and w["referred"] == {}
    assert client.get("/api/audit", headers=H["admin"]).json()["verified"]

    r = client.post(f"{base}/regions", headers=H["teacher"], json={           # the way out the message gives
        "op_id": op(), "expected_revision": w["revisions"]["Q22"], "page_no": 1, "revision": 2,
        "x": 0.05, "y": 0.05, "w": 0.9, "h": 0.4, "question_id": "Q22", "option_id": "A"})
    assert r.status_code == 200 and "Q22" in r.json()["referred"], r.text
    _post(client, H, bid, "Q22", "resolve", note="checked")
    assert _decide(client, H, draft).status_code == 200
    assert [(m["step_id"], m["examiner"]) for m in ws(client, H, bid)["marks"]] == [("S1", "teacher")]
