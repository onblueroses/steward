"""Questions persist and the answer starts the duty that asked."""

import pytest

from conftest import only_issues
from steward import Steward
from steward.inbox import make_event
from steward.models import ScriptedModel
from steward.questions import QuestionError
from steward.tools import Toolbox
from steward.triage import DemoModel


@pytest.fixture
def asked(root):
    only_issues(root, "4")
    s = Steward(root, DemoModel())
    assert s.run(now=1.0).ok
    (q,) = s.questions.all()
    return s, q


def test_the_demo_asks_with_context_options_and_a_recommendation(asked):
    _, q = asked
    assert q["status"] == "open" and q["context"]
    assert q["recommended"] in q["options"] and len(q["options"]) >= 2
    assert q["duty"] == "new-issue"


@pytest.mark.parametrize("options,recommended", [(["a"], "a"), (["a", "b"], "c")])
def test_invalid_question_is_refused(root, options, recommended):
    s = Steward(root, DemoModel())
    with pytest.raises(QuestionError):
        s.questions.ask("e-x", "Which?", "Context.", options, recommended, 1.0, "review")
    assert s.questions.all() == []


def test_only_one_answer_is_accepted(asked):
    s, q = asked
    uid = s.config.operator_uids[0]
    s.answer(q["id"], "keep-internal", uid=uid, now=2.0)
    with pytest.raises(QuestionError, match="already"):
        s.answer(q["id"], "approve-draft", uid=uid, now=3.0)
    assert s.questions.get(q["id"])["answer"] == "keep-internal"


def test_an_answer_must_be_one_of_the_options(asked):
    s, q = asked
    with pytest.raises(QuestionError, match="not an option"):
        s.answer(q["id"], "other", uid=s.config.operator_uids[0], now=2.0)


def test_the_answer_opens_its_duty_and_repeats_until_settled(asked):
    s, q = asked
    event = s.answer(q["id"], "keep-internal", uid=s.config.operator_uids[0], now=2.0)
    ignoring = ScriptedModel([])
    assert not Steward(s.root, ignoring).run(now=3.0).ok
    assert ignoring.duties == [q["duty"]]
    assert event.id in [e.id for e in s.inbox.pending()]

    report = Steward(s.root, DemoModel()).run(now=4.0)
    assert report.ok and report.handled == [event.id] and report.gate_calls == 0
    assert s.inbox.pending() == []
    assert s.tables.note("4") == "Operator decision: keep-internal."


def test_an_answer_stored_before_a_kill_reaches_the_inbox_at_the_next_start(asked):
    s, q = asked
    s.questions.answer(q["id"], "keep-internal", by="operator", now=2.0)
    assert s.inbox.pending() == []
    s.collect(3.0)
    (answer,) = s.inbox.pending()
    assert answer.data["answer"] == "keep-internal" and answer.data["duty"] == q["duty"]


def test_pending_answer_from_old_inbox_uses_the_question_ledger(asked):
    s, q = asked
    s.questions.answer(q["id"], "keep-internal", by="legacy-account", now=2.0)
    source = s.inbox.get(q["event_id"])
    prior = make_event("answer", "operator", "legacy-account", "operator", 2.0, {
        "question_id": q["id"], "question": q["question"], "answer": "keep-internal",
        "about_event": source.id, "about": source.data,
    }, key=("answer", q["id"]))
    s.inbox.put(prior)

    report = s.run(now=3.0)
    assert report.ok and report.handled == [prior.id]
    assert s.tables.note("4") == "Operator decision: keep-internal."


def test_the_model_has_no_tool_to_answer_its_own_question():
    assert not any("answer" in name for name in Toolbox.NAMES)


def test_answer_resumes_custom_waiting_duty_and_closes_its_wait(root):
    import json

    from conftest import call, event_for, reply

    only_issues(root, "2")
    s = Steward(root, DemoModel())
    s.collect(1.0)
    e = event_for(s, "2")
    model = ScriptedModel([
        reply(content=json.dumps({e.id: {"action": "run", "duty": "review"}})),
        reply(call("ask_operator", event_id=e.id, question="May we share a draft?", context="The agent asks to share.",
                   options=["yes", "no"], recommended="no"),
              call("wait", event_id=e.id, dependency="operator", look_again_at=10.0,
                   reason="The proposed share is at time 10."),
              call("settle", event_id=e.id, outcome="Waiting for a decision.")),
    ])
    assert Steward(root, model).run(now=1.0).ok
    (q,) = s.questions.all()
    assert s.tables.waits("2")[0]["dependency"] == q["id"]
    answer = s.answer(q["id"], "no", uid=s.config.operator_uids[0], now=2.0)
    model = ScriptedModel([reply(call("settle", event_id=answer.id, outcome="Keep the draft private."))])
    assert Steward(root, model).run(now=2.0).ok
    assert model.duties == ["review"]
    assert s.tables.waits("2") == []
    assert Steward(root, ScriptedModel([])).run(now=10.0).handled == []
