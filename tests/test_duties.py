"""Exercise the due list, family locks and per-run tool contract."""

import json
import signal

import pytest

from conftest import call, event_for, only_issues, reply, run_cli, write_script
from steward import Steward
from steward.models import ScriptedModel
from steward.router import families
from steward.triage import DemoModel
from test_kill import await_block


def test_due_list_opens_a_fresh_run_at_the_recorded_time(root):
    only_issues(root, "1")
    first = Steward(root, DemoModel())
    first.collect(10.0)
    event = event_for(first, "1")
    plan = ScriptedModel([
        reply(),
        reply(call("wait", event_id=event.id, dependency="a test result", look_again_at=20.0,
                   reason="The recorded result arrives at time 20."),
              call("note", event_id=event.id, text="Wait for the test."),
              call("settle", event_id=event.id, outcome="Waiting.")),
    ])
    assert Steward(root, plan).run(now=10.0).ok
    assert first.tables.note("1") == "Wait for the test."
    assert run_cli(root, "next-due").stdout.strip() == "20.0"
    early = ScriptedModel([])
    assert Steward(root, early).run(now=19.0).ok and early.duties == []
    at = Steward(root, DemoModel())
    report = at.run(now=20.0)
    assert report.ok and report.gate_calls == 0 and report.runs == len(report.handled) == 1
    assert at.tables.waits() == []
    assert at.run(now=21.0).handled == []
    assert run_cli(root, "next-due").stdout.strip() == ""


@pytest.mark.parametrize("name,args", [
    ("note", {"text": "Wait for the test."}),
    ("wait", {"dependency": "test", "look_again_at": 20.0, "reason": "The test completes at time 20."}),
])
@pytest.mark.parametrize("split_replies", [False, True])
def test_at_most_one_wait_or_note_per_run(root, name, args, split_replies):
    only_issues(root, "2")
    s = Steward(root, DemoModel())
    s.collect(1.0)
    e = event_for(s, "2")
    first, second = (call(name, event_id=e.id, **args) for _ in range(2))
    settle = call("settle", event_id=e.id, outcome="Done.")
    steps = [reply(first), reply(second, settle)] if split_replies else [reply(first, second, settle)]
    plan = ScriptedModel([reply(), *steps])
    report = Steward(root, plan).run(now=1.0)
    assert not report.ok and f"use {name} at most once" in report.failures[0]
    assert s.tables.note("2") is None and s.tables.waits() == []
    assert s.inbox.pending() == [e]


def test_incomplete_run_leaves_the_batch_pending_and_keeps_the_journal(root):
    only_issues(root, "5")
    s = Steward(root, DemoModel())
    s.collect(1.0)
    comments = [e.id for e in s.inbox.pending() if e.kind == "issue_comment"]
    choices = {e.id: {"action": "batch", "duty": "review"} for e in s.inbox.pending()}
    plan = ScriptedModel([reply(content=json.dumps(choices)), reply(
        call("set_labels", event_id=comments[0], labels=["docs"]),
        call("settle", event_id=comments[0], outcome="Done."),
    ), reply(content="I am done.")])
    report = Steward(root, plan).run(now=1.0)
    assert "settle every offered event" in report.failures[0]
    assert report.handled == [] and not s.paths.outcomes.exists()
    assert s.tracker.labels("5") == ["docs"] and len(s.journal.writes()) == 1
    assert len(s.inbox.pending()) == 4


def test_family_includes_siblings_with_an_unlisted_parent_and_related_issues():
    assert families({"1": ["parent"], "2": ["parent", "3"], "3": [], "4": []}) == {
        "1": ("1", "2", "3"), "2": ("1", "2", "3"), "3": ("1", "2", "3"), "4": ("4",),
    }


def test_related_arrival_waits_for_the_next_run_while_unrelated_work_proceeds(root, tmp_path):
    only_issues(root, "5")
    marker = tmp_path / "blocked"
    script = write_script(tmp_path / "script.json", [{}, "block"])
    child = run_cli(root, "--model", f"script:{script}", "run", wait=False,
                    env={"STEWARD_BLOCK_MARKER": str(marker)})
    try:
        await_block(child, marker)
        folder = root / "tracker" / "issues"
        (folder / "6.json").write_text(json.dumps({"title": "Add export", "body": "", "parent": "5"}))
        (folder / "7.json").write_text(json.dumps({"title": "Add filters", "body": ""}))
        other = Steward(root, DemoModel())
        report = other.run(now=2.0)
        assert report.ok and report.runs == 1 and len(report.busy) == 5
        assert other.tracker.labels("7") == ["enhancement"] and other.tracker.labels("6") == []
    finally:
        child.send_signal(signal.SIGKILL)
        assert child.wait() == -signal.SIGKILL

    assert other.run(now=3.0).ok
    assert other.tracker.labels("6") == ["enhancement"]
    assert other.inbox.pending() == []


def test_duty_uses_a_tool_result_before_it_decides(root):
    only_issues(root, "2")

    class WaitForDecision:
        def complete(self, messages, tools, *, duty):
            if duty == "gate":
                return reply(content="{}")
            event = json.loads(messages[1]["content"])["events"][0]
            if len(messages) == 2:
                return reply(call("ask_operator", event_id=event["id"], question="May we share the draft?",
                                  context="The worker requests a share.", options=["yes", "no"], recommended="no"))
            assistant, tool = messages[2:]
            assert assistant["role"] == "assistant"
            request, = assistant["tool_calls"]
            assert request["function"]["name"] == "ask_operator"
            assert tool["role"] == "tool" and tool["tool_call_id"] == request["id"]
            qid = json.loads(tool["content"])["result"]
            return reply(call("note", event_id=event["id"], text=f"Waiting for {qid}."),
                         call("settle", event_id=event["id"], outcome=f"Asked {qid}."))

    s = Steward(root, WaitForDecision())
    s.questions.ask("older-event", "Old question?", "Old context.", ["yes", "no"], "no", 0.0, "review")
    report = s.run(now=1.0)
    assert report.ok and report.runs == len(report.handled) == 1
    assert s.tables.note("2") == "Waiting for q-2."
    assert s.inbox.pending() == []


def test_tool_failure_reaches_the_model_and_prevents_a_clean_outcome(root):
    only_issues(root, "2")
    s = Steward(root, DemoModel())
    s.collect(1.0)
    event = event_for(s, "2")
    model = ScriptedModel([
        reply(),
        reply(call("set_labels", event_id=event.id, labels=["unknown"])),
        reply(call("settle", event_id=event.id, outcome="No change.")),
    ])
    report = Steward(root, model).run(now=1.0)
    result = model.requests[2][-1]
    assert result["role"] == "tool" and json.loads(result["content"]) == {
        "ok": False, "error": "unknown labels: ['unknown']",
    }
    assert not report.ok and "unknown labels" in report.failures[0]
    assert not s.paths.outcomes.exists() and s.inbox.pending() == [event]
