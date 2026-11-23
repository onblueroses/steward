"""The router makes one gate call and runs only its selected duties."""

import json

from conftest import call, event_for, only_issues, reply
from steward import Steward
from steward.gate import decisions
from steward.inbox import make_event
from steward.models import ScriptedModel
from steward.triage import DemoModel


def comment(s, issue, text):
    event = make_event("issue_comment", "local", "worker", "reporter", 2.0,
                       {"issue_id": issue, "text": text})
    s.inbox.put(event)
    return event


def test_one_gate_selects_skip_run_other_and_part_of_batch(root):
    only_issues(root, "2", "3")
    s = Steward(root, DemoModel())
    assert s.run(now=1.0).ok
    run = comment(s, "2", "What is next?")
    part = comment(s, "2", "One more detail.")
    skip = comment(s, "2", "No updates.")
    other = comment(s, "3", "The disk is full.")
    plan = {run.id: {"action": "run", "duty": "worker-question"},
            part.id: {"action": "batch", "duty": "worker-question"},
            skip.id: {"action": "no_change"},
            other.id: {"action": "other", "owner": "infrastructure"}}
    model = ScriptedModel([
        reply(content=json.dumps(plan)),
        reply(call("settle", event_id=run.id, outcome="Answered."),
              call("settle", event_id=part.id, outcome="Included.")),
        reply(call("report_to_owner", event_id=other.id, owner="infrastructure", summary="Disk full."),
              call("settle", event_id=other.id, outcome="Reported.")),
    ])
    report = Steward(root, model).run(now=2.0)
    assert report.ok and report.gate_calls == 1 and report.runs == 2
    assert model.duties == ["gate", "worker-question", "out-of-post"]
    assert set(report.handled) == {run.id, part.id, skip.id, other.id}
    assert [e["id"] for e in json.loads(model.requests[1][1]["content"])["events"]] == [run.id, part.id]


def test_gate_uncertainty_opens_review(root):
    only_issues(root, "2")
    s = Steward(root, DemoModel())
    s.collect(1.0)
    ev = event_for(s, "2")
    model = ScriptedModel([reply(content="uncertain"), reply(call("settle", event_id=ev.id, outcome="Reviewed."))])
    assert Steward(root, model).run(now=1.0).handled == [ev.id]
    assert model.duties == ["gate", "review"]
    assert decisions('{"bad":[]}', [ev], {"review": ""}, {}, "review") == {ev.id: ("review", "review")}


def test_empty_pass_calls_no_model(root):
    only_issues(root)
    model = ScriptedModel([])
    assert Steward(root, model).run(now=1.0).ok
    assert model.requests == []


def test_gate_sees_live_owner_and_family_facts(root):
    s = Steward(root, DemoModel())
    s.tracker.set_field("5", "assignees", ["demo-reviewer"])
    s.run(now=1.0)
    gate = next(r["body"]["input"] for r in s.record.entries()
                if r["kind"] == "model_input" and r["body"]["duty"] == "gate")
    row = next(r for r in gate["events"] if r["event"]["data"]["issue_id"] == "5")
    assert row["owner"]["senders"] == ["demo-reviewer"]
    assert [i["id"] for i in row["family"]] == ["6"]


def test_closed_new_issue_is_settled_by_program_without_a_call(root):
    only_issues(root, "2")
    model = ScriptedModel([])
    s = Steward(root, model)
    s.tracker.set_field("2", "state", "closed")
    report = s.run(now=1.0)
    assert report.ok and len(report.handled) == 1
    assert model.duties == [] and report.gate_calls == report.runs == 0
    assert s.record.search("model_call") == []
