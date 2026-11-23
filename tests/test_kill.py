"""Kill the real CLI at each durable boundary and restart it on the same state."""

import signal
import time

import pytest

from conftest import labels, only_issues, run_cli, write_script
from steward import Steward
from steward.journal import Journal
from steward.store import read
from steward.triage import DemoModel


def pending_kinds(root):
    return sorted(e.kind for e in Steward(root, DemoModel()).inbox.pending())


def await_block(child, marker):
    deadline = time.monotonic() + 30  # The inherited test deadline detects a failed child start.
    while not marker.exists():
        assert child.poll() is None, child.stderr.read()
        assert time.monotonic() < deadline, "the child did not reach the blocking step"
        time.sleep(0.05)


def test_kill_mid_duty_keeps_the_event_pending_and_the_restart_finishes_it(root, tmp_path):
    only_issues(root, "2")
    marker = tmp_path / "blocked"
    script = write_script(tmp_path / "script.json", [{}, "block"])
    child = run_cli(root, "--model", f"script:{script}", "run", wait=False,
                    env={"STEWARD_BLOCK_MARKER": str(marker)})
    try:
        await_block(child, marker)
        assert pending_kinds(root) == ["issue_opened"]
        assert labels(root, "2") == []
    finally:
        child.send_signal(signal.SIGKILL)
        assert child.wait() == -signal.SIGKILL

    restart = run_cli(root, "run")
    assert restart.returncode == 0, restart.stdout + restart.stderr
    assert pending_kinds(root) == [] and labels(root, "2") == ["enhancement"]


@pytest.mark.parametrize("point,landed", [("journal:after_fsync", False), ("journal:after_send", True)])
def test_kill_during_write_reports_an_open_entry(root, point, landed):
    only_issues(root, "2")
    child = run_cli(root, "run", env={"STEWARD_CRASH_AT": point})
    assert child.returncode == -signal.SIGKILL
    journal = Journal(root / "state" / "journal.jsonl")
    (entry,) = journal.open_entries()
    assert entry["kind"] == "labels" and entry["intended"] == ["enhancement"]
    assert labels(root, "2") == (["enhancement"] if landed else [])

    restart = run_cli(root, "run")
    assert restart.returncode == 0, restart.stdout + restart.stderr
    assert "Checked j-1" in restart.stdout
    assert journal.open_entries() == []
    assert labels(root, "2") == ["enhancement"]
    assert pending_kinds(root) == []


@pytest.mark.parametrize("point,outcomes", [("run:after_settlement", 0), ("settle:after_outcome", 1)])
def test_kill_before_ack_recovers_the_signed_settlement_without_a_model(root, point, outcomes):
    only_issues(root, "2")
    child = run_cli(root, "run", env={"STEWARD_CRASH_AT": point})
    assert child.returncode == -signal.SIGKILL
    assert pending_kinds(root) == ["issue_opened"]
    assert len(read(root / "state" / "outcomes.jsonl").rows) == outcomes

    restart = run_cli(root, "run")
    assert restart.returncode == 0, restart.stdout + restart.stderr
    assert "gate calls: 0, duty runs: 0, events settled: 1" in restart.stdout
    assert pending_kinds(root) == []
    assert len(read(root / "state" / "outcomes.jsonl").rows) == 1
    assert len(read(root / "state" / "inbox" / "acks.jsonl").rows) == 1


def test_kill_after_the_first_tool_call_resumes_the_unfinished_issue(root):
    only_issues(root, "1")
    child = run_cli(root, "run", env={"STEWARD_CRASH_AT": "run:after_tool"})
    assert child.returncode == -signal.SIGKILL
    assert pending_kinds(root) == ["issue_opened"]
    assert labels(root, "1") == ["bug", "needs-info"]

    restart = run_cli(root, "run")
    assert restart.returncode == 0, restart.stdout + restart.stderr
    s = Steward(root, DemoModel())
    assert s.inbox.pending() == []
    assert len(s.tracker.comments("1")) == len(s.tables.waits("1")) == 1
    assert [row["kind"] for row in s.journal.writes()] == ["labels", "comment"]
