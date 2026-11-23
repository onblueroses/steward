"""Write intent before sending. Undo applies only to a confirmed write."""

import json

import pytest

from conftest import event_for, labels, only_issues
from steward import Steward
from steward.tools import ToolFailure, Toolbox, undo_write
from steward.tracker import TrackerError
from steward.triage import DemoModel


def toolbox(root, dry_run=False):
    only_issues(root, "2")
    s = Steward(root, DemoModel(), dry_run=dry_run)
    s.collect(1.0)
    e = event_for(s, "2")
    return s, Toolbox(s, "new-issue", "2", {e.id: e}, 1.0), e.id


def comments(root, issue_id):
    return json.loads((root / "tracker" / "issues" / f"{issue_id}.json").read_text())["comments"]


def test_a_label_write_records_before_and_after(root):
    s, tb, eid = toolbox(root)
    assert tb.set_labels(eid, ["enhancement"]) == "j-1"
    entry = s.journal.entry("j-1")
    assert entry["before"] == [] and entry["intended"] == ["enhancement"]
    assert entry["end"]["ok"] is True and entry["end"]["after"] == ["enhancement"]


def test_undo_restores_the_labels(root):
    s, tb, eid = toolbox(root)
    tb.set_labels(eid, ["enhancement"])
    undo_write(s, "j-1", 2.0)
    assert labels(root, "2") == []
    assert s.journal.entry("j-2")["undo_of"] == "j-1"


def test_undo_refuses_when_the_state_changed_since(root):
    s, tb, eid = toolbox(root)
    tb.set_labels(eid, ["enhancement"])
    s.tracker.set_labels("2", ["question"])
    with pytest.raises(ToolFailure, match="changed since"):
        undo_write(s, "j-1", 2.0)
    assert labels(root, "2") == ["question"]


def test_a_comment_is_corrected_by_a_further_comment(root):
    s, tb, eid = toolbox(root)
    tb.comment(eid, "Please add a mock-up.")
    assert tb.comment(eid, "Please add a mock-up.") == "comment already present"
    undo_write(s, "j-1", 2.0)
    texts = [c["text"] for c in comments(root, "2")]
    assert texts == ["Please add a mock-up.", "Correction: please ignore my earlier comment (j-1)."]


def test_a_dry_run_journals_the_intent_and_sends_nothing(root):
    s, tb, eid = toolbox(root, dry_run=True)
    tb.set_labels(eid, ["enhancement"])
    assert labels(root, "2") == []
    assert s.journal.entry("j-1")["dry_run"] is True
    with pytest.raises(ToolFailure, match="dry run"):
        undo_write(s, "j-1", 2.0)
    assert Steward(root, DemoModel()).run(now=2.0).runs == 1


def test_a_failed_read_writes_nothing(root):
    s, tb, eid = toolbox(root)
    (root / "tracker/issues/2.json").rename(root / "tracker/2.json")
    with pytest.raises(TrackerError, match="no issue file"):
        tb.set_labels(eid, ["bug"])
    assert s.journal.writes() == []


def test_an_open_entry_becomes_an_event_at_start(root):
    s, _, _ = toolbox(root)
    s.journal.begin("labels", "2", [], ["bug"], False, 1.0)
    s.collect(2.0)
    (event,) = [e for e in s.inbox.pending() if e.kind == "open_write"]
    assert event.data["journal_id"] == "j-1"
    assert "outcome unknown" in event.data["note"]


def test_there_is_no_delete_send_or_body_edit_tool(root):
    _, tb, _ = toolbox(root)
    names = {spec["function"]["name"] for spec in tb.specs()}
    assert names == set(Toolbox.NAMES)
    assert not any(word in name for name in names for word in ("delete", "edit", "remove", "send"))
