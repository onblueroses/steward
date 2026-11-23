"""Lessons 10 and 11: a failed read, lookup or model call is a failure, never a clean result.

Each failure case has a control beside it that shows the same rig can pass.
"""

import json

import pytest

from conftest import call, event_for, only_issues, reply, run_cli
from steward import Steward
from steward.cli import main
from steward.liveness import check
from steward.models import ModelError, ScriptedModel
from steward.store import read
from steward.tracker import TrackerError
from steward.triage import DemoModel


def test_a_failed_model_call_is_recorded_and_acks_nothing(root):
    only_issues(root, "2")
    s = Steward(root, ScriptedModel([ModelError("endpoint refused the call")]))
    report = s.run(now=1.0)
    assert not report.ok and "endpoint refused" in report.failures[0]
    assert len(s.inbox.pending()) == 1
    assert check(s.config, 2.0)[0] == 1
    failures = [e for e in s.record.entries() if e["kind"] == "failure"]
    assert failures and "endpoint refused" in failures[0]["body"]["error"]


def test_control_a_working_model_acks_and_liveness_passes(root):
    only_issues(root, "2")
    s = Steward(root, DemoModel())
    assert s.run(now=1.0).ok
    assert s.inbox.pending() == []
    assert check(s.config, 2.0)[0] == 0


def test_an_unexpected_model_exception_is_a_failure_too(root):
    only_issues(root, "2")
    s = Steward(root, ScriptedModel([RuntimeError("socket closed")]))
    report = s.run(now=1.0)
    assert not report.ok and len(s.inbox.pending()) == 1


def test_a_duty_read_failure_keeps_the_event_pending(root):
    only_issues(root, "2")
    s = Steward(root, DemoModel())
    s.collect(1.0)
    ev = event_for(s, "2")
    model = ScriptedModel([reply(content=json.dumps({ev.id: {"action": "run", "duty": "new-issue"}})),
                           reply(call("settle", event_id=ev.id, outcome="Triaged."))])
    tracker = s.tracker
    get = tracker.get

    def fail_after_gate(issue):
        if model.duties:
            raise TrackerError("issue read failed after the gate")
        return get(issue)

    tracker.get = fail_after_gate
    report = Steward(root, model, tracker=tracker).run(now=1.0)
    assert not report.ok and "issue read failed" in report.failures[0]
    assert model.duties == ["gate"]
    assert not read(s.paths.outcomes).rows and s.inbox.pending() == [ev]


def test_an_unreadable_issue_file_is_a_failure_not_a_skipped_file(root):
    (root / "tracker" / "issues" / "9.json").write_text("{not json")
    s = Steward(root, DemoModel())
    report = s.run(now=1.0)
    assert any("9.json" in f for f in report.failures)
    assert report.handled == []  # A missing issue can hide a family relation.


def test_control_a_clean_tracker_reports_no_failure(root):
    assert Steward(root, DemoModel()).run(now=1.0).failures == []


def test_a_missing_tracker_folder_is_a_failure(root):
    (root / "tracker" / "issues").rename(root / "tracker" / "moved")
    assert any("missing" in f for f in Steward(root, DemoModel()).run(now=1.0).failures)


def test_a_bad_issue_id_is_refused(root):
    with pytest.raises(TrackerError):
        Steward(root, DemoModel()).tracker.get("../steward")


@pytest.mark.parametrize("name,args,message", [
    ("delete_issue", {}, "unavailable"),
    ("set_labels", {"labels": "bug"}, "invalid labels"),
    ("set_labels", {}, "missing"),
])
def test_unknown_tools_and_bad_arguments_do_not_settle(root, name, args, message):
    only_issues(root, "2")
    s = Steward(root, DemoModel())
    s.collect(1.0)
    ev = event_for(s, "2")
    model = ScriptedModel([reply(), reply(call(name, event_id=ev.id, **args),
                                         call("settle", event_id=ev.id, outcome="Done."))])
    report = Steward(root, model).run(now=1.0)
    assert not report.ok and message in report.failures[0]
    assert s.inbox.pending() == [ev] and s.journal.writes() == []


def test_cli_exit_codes(root, tmp_path, capsys):
    assert main(["--root", str(tmp_path / "nowhere"), "run"]) == 3      # no config: refused
    assert main(["--root", str(root), "verify"]) == 3                    # no outcome log yet: unusable
    assert main(["--root", str(root), "run"]) == 0
    assert main(["--root", str(root), "verify"]) == 0
    with open(root / "state" / "outcomes.jsonl", "a") as f:
        f.write('{"outcome": {"event_id": "e-x"}, "sig": "0"}\n')
    assert main(["--root", str(root), "verify"]) == 10
    assert main(["--root", str(root), "search", "("]) == 3              # bad pattern: refused
    assert main(["--root", str(root), "--model", "openai", "run"]) == 3  # no endpoint set: refused


def test_cli_in_a_child_process_maps_a_crash_to_a_refusal(root):
    (root / "steward.toml").write_text("[limits.x]\nvalue = 1\n")
    result = run_cli(root, "run")
    assert result.returncode == 3 and "refused" in result.stderr


def test_an_ack_without_a_signed_outcome_refuses_the_pass(root):
    only_issues(root, "2")
    s = Steward(root, DemoModel())
    s.collect(1.0)
    event = event_for(s, "2")
    s.inbox.ack(event.id, "unverified")
    report = s.run(now=1.0)
    assert not report.ok and "without a signed outcome" in report.failures[0]
    assert not read(s.paths.outcomes).rows and s.journal.writes() == []


def test_outside_liveness_checks_sourced_ages(root):
    config_path = root / "steward.toml"
    with config_path.open("a") as f:
        f.write('\n[limits.liveness_pass_age_seconds]\nvalue = 10\nkind = "ruling"\nsource = "Test schedule"\n')
    s = Steward(root, DemoModel())
    assert check(s.config, 0.0)[0] == 3
    assert s.run(now=1.0).ok
    assert check(s.config, 11.0)[0] == 0
    stale, lines = check(s.config, 12.0)
    assert stale == 1 and "Test schedule" in lines[-1]
    s.paths.stamp.write_text('{"at": "malformed"}')
    assert check(s.config, 12.0)[0] == 3
