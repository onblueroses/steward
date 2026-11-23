"""The audit stays searchable and each duty starts from the current item."""

import json

import pytest

from conftest import only_issues
from steward import Steward
from steward.record import SearchError
from steward.triage import DemoModel


class Spy(DemoModel):
    def __init__(self):
        self.requests = []

    def complete(self, messages, tools, *, duty):
        self.requests.append((duty, messages.copy()))
        return super().complete(messages, tools, duty=duty)


def test_fresh_runs_get_only_their_issue_facts_and_instructions(root):
    only_issues(root, "1", "2")
    model = Spy()
    s = Steward(root, model)
    s.tell("Audit marker 4711.", uid=s.config.operator_uids[0], now=1.0)
    assert s.run(now=1.0).ok
    before = s.record.path.read_bytes()
    assert s.run(now=2.0).ok
    assert s.record.path.read_bytes().startswith(before)

    duties = [(name, messages) for name, messages in model.requests if name != "gate"]
    starts = [(name, messages) for name, messages in duties if len(messages) == 2]
    assert [name for name, _ in starts].count("new-issue") == 2
    followup = next(messages for name, messages in duties if name == "follow-up")
    system, user = followup
    assert system["content"] == s.preamble + "\n\n" + s.duties["follow-up"]
    context = json.loads(user["content"])
    assert set(context) == {"events", "item", "family", "wait_rows", "owner", "note"}
    assert context["item"]["id"] == "1"
    assert context["wait_rows"][0]["dependency"] == "reproduction steps"
    assert context["note"] == "The bug waits for reproduction steps."
    assert "dark theme" not in user["content"] and "4711" not in user["content"]
    assert s.record.search("4711")
    assert not (s.paths.state / "folds.jsonl").exists()


def test_search_refuses_bad_patterns_and_partial_records(root):
    s = Steward(root, DemoModel())
    assert s.run(now=1.0).ok and s.record.search("model_call")
    with pytest.raises(SearchError, match="bad pattern"):
        s.record.search("[")
    with s.record.path.open("a") as f:
        f.write("{")
    with pytest.raises(SearchError, match="do not parse"):
        s.record.search("model_call")
