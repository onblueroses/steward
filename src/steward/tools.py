"""Validate each reply against the current duty before applying its tools."""

from __future__ import annotations

import inspect
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import uuid4

from . import store
from .inbox import Event
from .journal import journaled_write
from .models import ToolCall, tool_spec
from .tracker import STEWARD_AUTHOR

if TYPE_CHECKING:
    from .steward import Steward

FIELDS = {"labels", "state", "assignees"}


class ToolFailure(Exception):
    pass


@dataclass
class Toolbox:
    s: Steward
    duty: str
    issue_id: str
    events: dict[str, Event]
    now: float
    outcomes: dict[str, str] = field(default_factory=dict)
    waiting: tuple | None = None
    ticket_note: str | None = None
    questions: dict[str, str] = field(default_factory=dict)
    last_actions: dict[str, str] = field(default_factory=dict)

    NAMES = ("set_labels", "set_state", "set_assignees", "comment", "ask_operator",
             "report_to_owner", "wait", "note", "settle")
    OUTSIDE = ("report_to_owner", "settle")

    def specs(self) -> list[dict]:
        names = self.OUTSIDE if self.duty == self.s.config.report_duty else self.NAMES
        return [tool_spec(getattr(self, name)) for name in names]

    def validate(self, calls: list[ToolCall]) -> None:
        specs = {spec["function"]["name"]: spec["function"]["parameters"]["properties"]
                 for spec in self.specs()}
        used = {"wait": self.waiting is not None, "note": self.ticket_note is not None}
        settled = set(self.outcomes)
        last_actions = self.last_actions.copy()
        outside = self.duty == self.s.config.report_duty
        for call in calls:
            name, args = call.name, call.arguments
            if name not in specs:
                raise ToolFailure(f"tool {name!r} is unavailable for this duty")
            try:
                inspect.signature(getattr(self, name)).bind(**args)
            except TypeError as exc:
                raise ToolFailure(f"{name}: {exc}") from exc
            for key, value in args.items():
                if not _matches(value, specs[name][key]):
                    raise ToolFailure(f"{name}: invalid {key}")
            eid = args["event_id"]
            if eid not in self.events or eid in settled:
                raise ToolFailure(f"{name}: event {eid} is unavailable")
            if name in used:
                if used[name]:
                    raise ToolFailure(f"use {name} at most once per duty run")
                used[name] = True
            previous = last_actions.get(eid)
            if ((name == "report_to_owner" and previous is not None)
                    or (previous == "report_to_owner" and name != "settle")
                    or (outside and name == "settle" and previous != "report_to_owner")):
                raise ToolFailure("report to the owner and settle without further actions")
            last_actions[eid] = name
            if name == "settle":
                if not args["outcome"].strip():
                    raise ToolFailure("give the event outcome")
                settled.add(eid)

    def apply(self, call: ToolCall) -> str:
        result = getattr(self, call.name)(**call.arguments)
        self.last_actions[call.arguments["event_id"]] = call.name
        return result

    def _issue(self) -> str:
        if not self.issue_id:
            raise ToolFailure("this event has no issue")
        return self.issue_id

    def _field(self, field_name: str, value: str | list[str]) -> str:
        issue = self._issue()
        owners = self.s.tracker.owners(issue)
        self.s.tables.index_owners(self.s.tracker.source, {issue: owners})
        if owners:
            raise ToolFailure(f"issue {issue} has an assignee. The demo cannot change {field_name}.")
        return change_field(self.s, issue, field_name, value, self.now)

    def set_labels(self, event_id: str, labels: list[str]) -> str:
        """Set the issue labels. Use the ID of the event that calls for this change."""
        if unknown := set(labels) - set(self.s.config.labels):
            raise ToolFailure(f"unknown labels: {sorted(unknown)}")
        return self._field("labels", sorted(set(labels)))

    def set_state(self, event_id: str, state: str) -> str:
        """Set the issue state to open or closed."""
        if state not in {"open", "closed"}:
            raise ToolFailure("state must be open or closed")
        return self._field("state", state)

    def set_assignees(self, event_id: str, assignees: list[str]) -> str:
        """Set the issue assignees. Use account names from the tracker."""
        return self._field("assignees", sorted(set(assignees)))

    def comment(self, event_id: str, text: str) -> str:
        """Add a comment to the issue. Keep existing text in place."""
        if not text.strip():
            raise ToolFailure("give the comment text")
        key = store.digest(("comment", event_id, text))
        return add_comment(self.s, self._issue(), text, self.now, key)

    def ask_operator(self, event_id: str, question: str, context: str, options: list[str], recommended: str) -> str:
        """Ask one question with options and a recommendation. The answer starts this duty again."""
        qid = self.s.questions.ask(event_id, question, context, options, recommended, self.now, self.duty)
        self.questions[event_id] = qid
        return qid

    def report_to_owner(self, event_id: str, owner: str, summary: str) -> str:
        """File a report for an owner from the duty file. Then settle the event."""
        owners = self.s.config.owners
        if owner not in owners or not summary.strip():
            raise ToolFailure("give a known owner and a summary")
        previous = store.read(self.s.paths.reports)
        if previous.bad_lines:
            raise ToolFailure("report log has unreadable rows")
        for row in previous.rows:
            report = row.get("report", {})
            if report.get("event_id") == event_id and self.s.signer.verify(report, row.get("sig")):
                return f"reported to {report['owner']}"
        report = {"event_id": event_id, "owner": owners[owner], "summary": summary, "at": self.now,
                  "dry_run": self.s.dry_run}
        store.append(self.s.paths.reports, {"report": report, "sig": self.s.signer.sign(report)})
        return f"reported to {owners[owner]}"

    def wait(self, event_id: str, dependency: str, look_again_at: float, reason: str) -> str:
        """Record one wait. Give its dependency, Unix time and reason. Use operator for the question you ask here."""
        if not math.isfinite(look_again_at) or not dependency.strip() or not reason.strip():
            raise ToolFailure("give a dependency, a finite time and a reason")
        if dependency == "operator":
            if event_id not in self.questions:
                raise ToolFailure("ask the operator before waiting for an answer")
            dependency = self.questions[event_id]
        wait_id = "w-" + store.digest(event_id)[:12]
        self.waiting = (wait_id, self._issue(), dependency, self.now, look_again_at, reason)
        return wait_id

    def note(self, event_id: str, text: str) -> str:
        """Replace the issue's ticket note with its current decision or next action."""
        self._issue()
        if not text.strip():
            raise ToolFailure("give the ticket note text")
        self.ticket_note = text
        return text

    def settle(self, event_id: str, outcome: str) -> str:
        """Give the outcome of one offered event. Settle each event after its other actions."""
        if not outcome.strip():
            raise ToolFailure("give the event outcome")
        self.outcomes[event_id] = outcome
        return outcome


def _matches(value: object, spec: dict) -> bool:
    kind = spec["type"]
    if kind == "array":
        return isinstance(value, list) and all(_matches(item, spec["items"]) for item in value)
    if kind == "number":
        return type(value) in (int, float)
    return type(value) is {"string": str, "integer": int, "boolean": bool}[kind]


def read_field(s: Steward, issue: str, name: str):
    if name == "labels":
        return s.tracker.labels(issue)
    return s.tracker.get(issue)[name]


def change_field(s: Steward, issue: str, name: str, value, now: float,
                 undo_of: str | None = None) -> str:
    if name not in FIELDS:
        raise ToolFailure("author text cannot be edited")
    read = lambda: read_field(s, issue, name)
    if read() == value:
        return f"{name} unchanged on issue {issue}"
    return journaled_write(
        s.journal, kind=name, target=issue, read=read,
        send=lambda: s.tracker.set_field(issue, name, value),
        intended=value, expect=value, dry_run=s.dry_run, at=now, undo_of=undo_of,
    )


def add_comment(s: Steward, issue: str, text: str, now: float, key: str,
                undo_of: str | None = None) -> str:
    comment = next(
        (entry["intended"] for entry in reversed(s.journal.writes())
         if entry["kind"] == "comment" and entry["target"] == issue and not entry["dry_run"]
         and entry["intended"].get("key") == key and entry["intended"].get("text") == text),
        {"author": STEWARD_AUTHOR, "text": text, "key": key, "id": uuid4().hex},
    )

    def present():
        return comment in s.tracker.comments(issue)

    if present():
        return "comment already present"
    return journaled_write(
        s.journal, kind="comment", target=issue, read=present,
        send=lambda: s.tracker.add_comment(issue, comment),
        intended=comment, expect=True, dry_run=s.dry_run, at=now, undo_of=undo_of,
    )


def undo_write(s: Steward, journal_id: str, now: float) -> str:
    entry = s.journal.entry(journal_id)
    if entry is None:
        raise ToolFailure(f"no journal entry {journal_id}")
    end = entry["end"]
    if end is None or not end["ok"]:
        raise ToolFailure(f"{journal_id} has no confirmed write. Check the issue first.")
    if entry["dry_run"]:
        raise ToolFailure(f"{journal_id} was a dry run")
    issue, name = entry["target"], entry["kind"]
    with s.lock_issue(issue, blocking=True):
        if name in FIELDS:
            if read_field(s, issue, name) != end["after"]:
                raise ToolFailure(f"{name} changed since {journal_id}")
            jid = change_field(s, issue, name, entry["before"], now, undo_of=journal_id)
            return f"{journal_id} undone on issue {issue} ({jid})"
        if name == "comment":
            text = f"Correction: please ignore my earlier comment ({journal_id})."
            key = store.digest(("undo", journal_id))
            jid = add_comment(s, issue, text, now, key, undo_of=journal_id)
            return f"{journal_id} corrected with a further comment ({jid})"
        raise ToolFailure(f"{journal_id} has no undo")
