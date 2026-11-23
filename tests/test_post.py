"""Work outside the post ends with a report. It has no tracker write tool."""

import pytest

from conftest import call, event_for, labels, only_issues, reply
from steward import Steward
from steward.models import ScriptedModel
from steward.store import read
from steward.tools import ToolFailure, Toolbox
from steward.triage import DemoModel


def test_an_out_of_post_event_gets_one_report_and_no_domain_write(root):
    only_issues(root, "3")
    s = Steward(root, DemoModel())
    report = s.run(now=1.0)
    (row,) = read(s.paths.reports).rows
    assert row["report"]["owner"] == "the infrastructure owner"
    assert s.journal.writes() == [] and labels(root, "3") == []
    assert report.runs == len(report.handled) == 1
    assert s.run(now=1.0).handled == []


def test_an_in_post_event_gets_a_domain_write_and_no_report(root):
    only_issues(root, "2")
    s = Steward(root, DemoModel())
    assert s.run(now=1.0).ok
    assert read(s.paths.reports).rows == [] and len(s.journal.writes()) == 1


def test_outside_duty_can_only_report_and_settle(root):
    s = Steward(root, DemoModel())
    s.collect(1.0)
    event = event_for(s, "3")
    tools = Toolbox(s, "out-of-post", "3", {event.id: event}, 1.0)
    assert [spec["function"]["name"] for spec in tools.specs()] == ["report_to_owner", "settle"]
    with pytest.raises(ToolFailure, match="known owner"):
        tools.report_to_owner(event.id, "other", "Some report.")
    assert read(s.paths.reports).rows == []


def test_an_unoffered_event_cannot_be_settled(root):
    only_issues(root, "2")
    s = Steward(root, ScriptedModel([reply(), reply(call("settle", event_id="e-other", outcome="Done."))]))
    report = s.run(now=1.0)
    assert not report.ok and "unavailable" in report.failures[0]
    assert len(s.inbox.pending()) == 1
