"""Replay in isolation and count changes the gate misses."""

import json

import pytest

from conftest import EXAMPLE
from steward.cli import main
from steward.models import Reply
from steward.rehearse import rehearse
from steward.store import read
from steward.triage import DemoModel


@pytest.fixture
def result(root, tmp_path):
    return rehearse(root, EXAMPLE / "recording.jsonl", DemoModel(), out=tmp_path / "rehearsal")


def test_the_rehearsal_handles_the_recording_without_failure(result):
    assert result["failures"] == [] and result["missed_changes"] == []
    assert result["settled"] > result["events"] and result["pending"] == 0
    assert result["gate_events_with_expected_change"] > 0


def test_the_rehearsal_counts_writes_and_tools(result):
    assert result["writes_by_kind"]["labels"] > 0 and result["writes_by_kind"]["report"] == 3
    assert result["tool_calls_by_name"]["settle"] > 0


def test_rehearsal_writes_are_journaled_and_never_sent(result, root, tmp_path):
    state = tmp_path / "rehearsal" / "state"
    begins = [r for r in read(state / "journal.jsonl").rows if r["phase"] == "begin"]
    assert begins and all(r["dry_run"] for r in begins)
    reports = read(state / "reports.jsonl").rows
    assert all(r["report"]["dry_run"] for r in reports)
    assert not (root / "state").exists()


def test_rehearsal_does_not_use_the_live_state_path(root, tmp_path):
    live = tmp_path / "live"
    path = root / "steward.toml"
    path.write_text(path.read_text().replace('state = "state"', f'state = "{live}"'))
    result = rehearse(root, EXAMPLE / "recording.jsonl", DemoModel(), out=tmp_path / "run")
    assert result["failures"] == [] and not live.exists()


def test_rehearsal_detects_a_missed_change_without_showing_the_label(root, tmp_path):
    class SkipQuestions(DemoModel):
        def complete(self, messages, tools, *, duty):
            reply = super().complete(messages, tools, duty=duty)
            assert "expected_change" not in messages[-1]["content"]
            if duty == "gate":
                choices = json.loads(reply.content)
                if "e-recorded-question" in choices:
                    choices["e-recorded-question"] = {"action": "no_change"}
                return Reply(json.dumps(choices))
            return reply

    result = rehearse(root, EXAMPLE / "recording.jsonl", SkipQuestions(), out=tmp_path / "run")
    assert result["failures"] == []
    assert result["missed_changes"] == ["e-recorded-question"]


def test_the_demo_runs_end_to_end(tmp_path, capsys):
    assert main(["demo", str(tmp_path / "demo")]) == 0
    out = capsys.readouterr().out
    assert "reported to the infrastructure owner" in out
    assert "answered the worker" in out and "checked the wait" in out
    assert "11 signed rows, all valid" in out
