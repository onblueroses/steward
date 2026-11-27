import json
from dataclasses import asdict

import pytest

from steward.memory import Memory, Message, Ruler, Span, View, most_due
from steward.storage import append_row


def summarize(task, submit):
    assert submit("summary").accepted


def test_ruler_measures_utf8_and_shows_only_a_fitting_head():
    ruler = Ruler(limit=5)
    verdict = ruler.submit("aé🙂")
    assert not verdict.accepted and not verdict.finished
    assert verdict.feedback == "7 bytes. Fitting head\naé\nPlease rewrite it shorter."
    assert ruler.submit("ééa").accepted
    assert ruler.result == "ééa"
    with pytest.raises(RuntimeError):
        ruler.submit("again")


def test_ruler_keeps_shortest_submission_at_cap():
    ruler = Ruler(limit=4, cap=3)
    assert not ruler.submit("abcdef").finished
    assert not ruler.submit("ééa").finished
    last = ruler.submit("abcdefg")
    assert last.finished and not last.accepted
    assert ruler.result == "ééa"


def rollback_push(new, states):
    if not states:
        return [(new, False)]
    newest, held = states[0]
    if not held:
        return [(newest, True), *states[1:]]
    return [(new, False), *rollback_push(newest, states[1:])]


class AllBuilt:
    def __contains__(self, span):
        return True


def test_due_order_reproduces_the_reference_rollback_push():
    actual = []
    rollback = []
    built = AllBuilt()
    # The upstream regression checks the first 20,001 pushes.
    for message_id in range(20_001):
        rollback = rollback_push(message_id, rollback)
        actual.append(Span(message_id, 1))
        starts = [start for start, _ in reversed(rollback)] + [message_id + 1]
        expected = [Span(start, end - start) for start, end in zip(starts, starts[1:])]
        while len(actual) > len(expected):
            index, parent = most_due(actual, message_id + 1, built)
            actual[index:index + 2] = [parent]
        assert actual == expected


def test_due_uses_pair_end_and_breaks_ties_by_older_pair():
    lines = [Span(0, 4), Span(4, 4), Span(8, 1), Span(9, 1)]
    built = {Span(0, 8), Span(8, 2)}
    assert most_due(lines, 10, built) == (2, Span(8, 2))
    lines = [Span(0, 4), Span(4, 4), Span(8, 2), Span(10, 2), Span(12, 1), Span(13, 1)]
    # At total 15, both scores are 2. The older pair wins.
    assert most_due(lines, 15, {Span(0, 8), Span(12, 2)}) == (0, Span(0, 8))


def test_view_batches_wait_for_built_parents_and_resume_below_high_mark():
    leaves = {Span(index, 1): "x" * 15 for index in range(4)}
    view = View((23, 60))
    for index in range(3):
        view.append(index)
        assert not view.settle(index + 1, leaves)
        assert not view.shrinking
    view.append(3)
    assert not view.settle(4, leaves)
    assert view.shrinking
    leaves[Span(0, 2)] = "left"
    assert view.settle(4, leaves)
    assert view.shrinking and view.lines == [Span(0, 2), Span(2, 1), Span(3, 1)]
    leaves[Span(2, 2)] = "right"
    assert view.settle(4, leaves)
    assert not view.shrinking
    assert view.lines == [Span(0, 2), Span(2, 2)]


def test_log_is_verbatim_append_only_and_zoom_reaches_original(tmp_path):
    memory = Memory(tmp_path, summarize, line_bytes=18)
    original = " \r\nwords 🙂\n  "
    memory.append("user", original, "then")
    memory.compact()
    log_before = memory.log.read_bytes()
    tree_before = memory.tree.read_bytes()
    log_inode = memory.log.stat().st_ino
    memory.append("assistant", "a second message", "later")
    memory.compact()
    assert memory.log.read_bytes().startswith(log_before)
    assert memory.log.stat().st_ino == log_inode
    assert memory.tree.read_bytes().startswith(tree_before)
    assert memory.zoom(0, 2)[0].startswith("0+1|summary")
    assert memory.zoom(0, 1) == Message(0, "user", original, "then")
    with pytest.raises(ValueError):
        memory.zoom(1, 2)
    with pytest.raises(ValueError):
        memory.zoom(0, 4)


def test_restart_uses_saved_views_and_appends_only_missing_suffix(tmp_path):
    memory = Memory(tmp_path, summarize)
    for text in ("first", "second"):
        memory.append("note", text, "then")
        memory.compact()
    # Both layouts are valid and differ from a replay of the two short notes.
    snapshot = {
        "chat": {"lines": [[0, 2]], "shrinking": True},
        "compaction": {"lines": [[0, 1], [1, 1]], "shrinking": False},
    }
    memory.snapshot.write_text(json.dumps(snapshot))
    log_before = memory.log.read_bytes()
    append_row(memory.log, asdict(Message(2, "note", "after checkpoint", "later")))
    tree_before = memory.tree.read_bytes()
    reopened = Memory(tmp_path, summarize)
    assert reopened.chat_view.lines == [Span(0, 2), Span(2, 1)]
    assert reopened.chat_view.shrinking
    assert reopened.compaction_view.lines == [Span(0, 1), Span(1, 1), Span(2, 1)]
    assert reopened.log.read_bytes().startswith(log_before)
    assert reopened.tree.read_bytes() == tree_before
    assert "0+2|" in reopened.turn_view()
    memory.snapshot.rename(tmp_path / "saved-view.json")
    with pytest.raises(ValueError, match="Restore view.json"):
        Memory(tmp_path, summarize)


def test_oversize_or_pending_nodes_keep_the_prompt_bounded_without_losing_zoom(tmp_path):
    def oversize(task, submit):
        submit("x" * 1000)

    memory = Memory(tmp_path, oversize, line_bytes=10, refusal_cap=1, chat_marks=(20, 30))
    for index in range(8):
        memory.append("note", f"original message {index}", "then")
    memory.compact()
    view = memory.turn_view()
    assert "Earlier messages through 7 are available via zoom." in view
    assert "x" * 1000 not in view
    assert memory.zoom(7, 1).text == "original message 7"


def test_compaction_retries_failed_nodes_and_builds_unblocked_parents(tmp_path):
    attempts = []

    def fail_once(task, submit):
        attempts.append(task.span)
        if len(attempts) == 1:
            return
        submit("fits")

    memory = Memory(tmp_path, fail_once, line_bytes=10)
    memory.append("note", "needs a summary", "today")
    memory.compact()
    assert Span(0, 1) in memory.failures
    assert "(pending summary)" in memory.turn_view()
    memory.append("note", "ok", "today")
    memory.compact()
    assert not memory.failures
    assert Span(0, 2) in memory.nodes
    assert attempts.count(Span(0, 1)) == 2
