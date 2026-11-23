"""Check the write rules in the fictional tracker."""

import pytest

from conftest import call, only_issues, reply
from steward import Steward
from steward.inbox import make_event
from steward.models import Reply
from steward.tracker import TrackerError
from steward.triage import DemoModel


@pytest.mark.parametrize("name,args,key,desired", [
    ("set_labels", {"labels": ["docs"]}, "labels", ["docs"]),
    ("set_state", {"state": "closed"}, "state", "closed"),
    ("set_assignees", {"assignees": ["reviewer"]}, "assignees", ["reviewer"]),
])
def test_assignee_added_during_a_run_blocks_protected_writes(root, name, args, key, desired):
    only_issues(root, "2")
    s = Steward(root, DemoModel())
    assert s.run(now=1.0).ok
    event = make_event("issue_comment", "local", "demo-reporter", "reporter", 2.0,
                       {"issue_id": "2", "text": "Please update this issue."})
    s.inbox.put(event)

    class AssignWhileModelRuns:
        def complete(self, messages, tools, *, duty):
            if duty == "gate":
                return Reply("{}")
            if messages[-1]["role"] == "tool":
                return Reply("The tracker refused the change.")
            s.tracker.set_field("2", "assignees", ["demo-reviewer"])
            return reply(call(name, event_id=event.id, **args),
                         call("settle", event_id=event.id, outcome="Changed."))

    report = Steward(root, AssignWhileModelRuns()).run(now=2.0)
    assert not report.ok
    assert s.tracker.get("2")[key] != desired
    assert s.tables.owner("2")["senders"] == ["demo-reviewer"]
    assert s.inbox.pending() == [event]
    assert "has an assignee" in report.failures[0]
    assert len(s.journal.writes()) == 1


def test_author_text_is_immutable_and_comments_append(root):
    only_issues(root, "5")
    s = Steward(root, DemoModel())
    before = s.tracker.get("5")
    with pytest.raises(TrackerError, match="author text"):
        s.tracker.set_field("5", "body", "Rewrite the author's words.")
    assert s.run(now=1.0).ok
    after = s.tracker.get("5")
    assert after["body"] == before["body"]
    assert after["comments"][:len(before["comments"])] == before["comments"]
    assert len(after["comments"]) == len(before["comments"]) + 1
    assert after["comments"][-1]["author"] == "steward"


def test_local_writes_preserve_the_file_identity_and_permissions(root):
    s = Steward(root, DemoModel())
    path = root / "tracker" / "issues" / "2.json"
    path.chmod(0o640)
    before = path.stat()
    s.tracker.set_field("2", "labels", ["docs"])
    after = path.stat()
    assert (after.st_uid, after.st_gid, after.st_mode) == (before.st_uid, before.st_gid, before.st_mode)
    assert s.tracker.labels("2") == ["docs"]
