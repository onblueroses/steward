"""Replay recorded events without a live tracker or live state."""

from __future__ import annotations

import shutil
import time
from collections import Counter
from dataclasses import replace
from itertools import groupby
from pathlib import Path

from . import store
from .inbox import Event
from .models import Model
from .steward import Steward
from .tracker import SnapshotTracker


def load_recording(path: Path) -> list[Event]:
    rows = store.read(path)
    if rows.bad_lines:
        raise ValueError(f"{path}: lines {rows.bad_lines} do not parse")
    return [Event(**{k: r[k] for k in Event.__dataclass_fields__ if k in r}) for r in rows.rows]


def rehearse(root: Path, recording: Path, model: Model, out: Path | None = None) -> dict:
    events = sorted(load_recording(recording), key=lambda event: event.at)
    out = out or root / "rehearsals" / time.strftime("%Y%m%dT%H%M%S")
    out.mkdir(parents=True, exist_ok=False)
    for name in ("steward.toml", "PREAMBLE.md"):
        shutil.copy(root / name, out / name)
    shutil.copytree(root / "duties", out / "duties")
    tracker = SnapshotTracker([])
    steward = Steward(out, model, dry_run=True, tracker=tracker, state_dir=out / "state")
    passes = []
    expected = {}
    for at, batch in groupby(events, key=lambda event: event.at):
        for event in batch:
            data = {**event.data}
            expected[event.id] = data.pop("expected_change", None)
            event = replace(event, data=data)
            tracker.observe(event)
            if event.kind == "answer":
                q = steward.questions.get(data["question_id"])
                if q and q["status"] == "open" and data["answer"] in q["options"]:
                    steward.questions.answer(q["id"], data["answer"], event.sender, at)
                    event = steward._answer_event(steward.questions.get(q["id"]))
            steward.inbox.put(event)
        passes.append(steward.run(now=at))
    entries = steward.record.entries()
    tools = Counter(r["body"]["name"] for r in entries if r["kind"] == "tool")
    skipped = {eid for r in entries if r["kind"] == "gate_decisions"
               for eid, (choice, _) in r["body"].items() if choice == "no_change"}
    writes = Counter(r["kind"] for r in steward.journal.writes())
    writes["report"] = len(store.read(steward.paths.reports).rows)
    writes["question"] = len(steward.questions.all())
    return {
        "folder": str(out),
        "events": len(events),
        "settled": sum(len(p.handled) for p in passes),
        "pending": len(steward.inbox.pending()),
        "gate_calls": sum(p.gate_calls for p in passes),
        "duty_runs": sum(p.runs for p in passes),
        "writes_by_kind": dict(sorted((k, v) for k, v in writes.items() if v)),
        "tool_calls_by_name": dict(sorted(tools.items())),
        "gate_events_with_expected_change": sum(value is True for value in expected.values()),
        "missed_changes": sorted(eid for eid in skipped if expected.get(eid) is True),
        "failures": [failure for p in passes for failure in p.failures],
    }
