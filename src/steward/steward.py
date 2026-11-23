"""Collect and process one snapshot of the inbox."""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import config as config_mod
from . import gate, router, store
from .inbox import Event, Inbox, make_event
from .journal import Journal
from .models import Model, ModelError, Reply
from .questions import Questions
from .record import Record
from .signing import Signer
from .tables import Tables
from .tools import ToolFailure, Toolbox
from .tracker import LocalTracker, Tracker, TrackerError


class IdentityError(Exception):
    pass


@dataclass(frozen=True)
class Paths:
    state: Path

    @property
    def inbox(self) -> Path: return self.state / "inbox"
    @property
    def journal(self) -> Path: return self.state / "journal.jsonl"
    @property
    def outcomes(self) -> Path: return self.state / "outcomes.jsonl"
    @property
    def reports(self) -> Path: return self.state / "reports.jsonl"
    @property
    def questions(self) -> Path: return self.state / "questions.sqlite"
    @property
    def key(self) -> Path: return self.state / "key"
    @property
    def stamp(self) -> Path: return self.state / "stamp.json"
    @property
    def locks(self) -> Path: return self.state / "families"


@dataclass
class PassReport:
    runs: int = 0
    gate_calls: int = 0
    handled: list[str] = field(default_factory=list)
    busy: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures


class Steward:
    def __init__(self, root: Path, model: Model, *, dry_run: bool = False,
                 tracker: Tracker | None = None, clock=time.time, state_dir: Path | None = None):
        self.root = Path(root)
        config = config_mod.load(self.root / "steward.toml")
        workspace_state = config.state_dir
        if state_dir is not None or dry_run:
            config = replace(config, state_dir=state_dir or config.state_dir / "dry-run")
        self.config = config
        self.paths = Paths(config.state_dir)
        self.model, self.dry_run, self.clock = model, dry_run, clock
        try:
            self.preamble = (self.root / "PREAMBLE.md").read_text(encoding="utf-8")
            self.duties = {p.stem: p.read_text(encoding="utf-8")
                           for p in sorted((self.root / "duties").glob("*.md"))}
        except OSError as exc:
            raise config_mod.ConfigError(f"cannot read the preamble or duties: {exc}") from exc
        if any(not re.fullmatch(r"[a-z][a-z0-9-]*", name) or name == "gate" for name in self.duties):
            raise config_mod.ConfigError("duty file names must be lowercase labels. The label gate is reserved.")
        for duty in (*config.routes.values(), config.review_duty, config.report_duty):
            if not isinstance(duty, str) or duty not in self.duties:
                raise config_mod.ConfigError(f"no duty file for {duty!r}")
        with store.lock(self.paths.state / "init.lock"):
            self.signer = Signer.load(self.paths.key, create=True)
            self.questions = Questions(self.paths.questions)
            self.tables = Tables(self.paths.state / "duties.sqlite")
        self.inbox = Inbox(self.paths.inbox)
        self.record = Record(self.paths.state / "record.jsonl")
        self.journal = Journal(self.paths.journal)
        self.tracker = tracker if tracker is not None else LocalTracker(
            config.tracker_dir, Journal(Paths(workspace_state).journal),
        )

    def _operator(self, uid: int) -> str:
        if uid not in self.config.operator_uids:
            raise IdentityError("the current account is not a demo operator")
        return "demo-operator"

    def tell(self, text: str, uid: int, now: float | None = None) -> Event:
        now = self.clock() if now is None else now
        sender = self._operator(uid)
        event = make_event("message", "operator", sender, "operator", now, {"text": text},
                           key=("message", sender, now, text))
        self.inbox.put(event)
        return event

    def answer(self, qid: str, option: str, uid: int, now: float | None = None) -> Event:
        now = self.clock() if now is None else now
        self.questions.answer(qid, option, self._operator(uid), now)
        event = self._answer_event(self.questions.get(qid))
        self.inbox.put(event)
        return event

    def _answer_event(self, question: dict) -> Event:
        about = self.inbox.get(question["event_id"])
        if about is None:
            raise TrackerError(f"question {question['id']} has no source event")
        data = {"question_id": question["id"], "question": question["question"], "answer": question["answer"],
                "about_event": about.id, "issue_id": router.subject(about), "duty": question["duty"]}
        return make_event("answer", "operator", "demo-operator", "operator", question["answered_at"],
                          data, key=("answer", question["id"]))

    def _pending_event(self, event: Event) -> Event:
        if event.kind != "answer":
            return event
        question = self.questions.get(event.data.get("question_id"))
        if question and question["status"] == "answered":
            answer = self._answer_event(question)
            if event.id == answer.id:
                return answer
        raise IdentityError("answer does not match the question ledger")

    def lock_issue(self, issue: str, *, blocking: bool):
        return store.lock(self.paths.locks / store.digest(issue), blocking=blocking)

    def collect(self, now: float) -> list[str]:
        events, failures = self.tracker.ingest(now)
        _, owners = self.tracker.layout()
        if not failures:
            self.tables.index_owners(self.tracker.source, owners, refresh=True)
        for event in events:
            self.inbox.put(event)
        for wait in self.tables.due(now):
            self.inbox.put(make_event("due", "ledger", self.config.name, "system", wait["look_again_at"],
                                      {"issue_id": wait["issue_id"], "wait": wait}, key=("due", wait["id"])))
        for q in self.questions.all("answered"):
            self.inbox.put(self._answer_event(q))
        for j in self.journal.open_entries():
            self.inbox.put(make_event(
                "open_write", "journal", self.config.name, "system", now,
                {"issue_id": j["target"], "journal_id": j["id"], "kind": j["kind"],
                 "intended": j["intended"], "note": "Write begun, outcome unknown. Check the issue."},
                key=("open_write", j["id"]),
            ))
        for name, lines in self.inbox.bad_lines().items():
            failures.append(f"{name}: lines {lines} do not parse")
        return failures

    def _check_acks(self) -> None:
        acks = store.read(self.inbox.acks_path).rows
        outcomes = store.read(self.paths.outcomes)
        if outcomes.bad_lines:
            raise IdentityError("outcome log has unreadable rows")
        signatures = {}
        for row in outcomes.rows:
            outcome, sig = row.get("outcome"), row.get("sig")
            if not isinstance(outcome, dict) or not self.signer.verify(outcome, sig):
                raise IdentityError("outcome log has an invalid signature")
            signatures.setdefault(outcome["event_id"], set()).add(sig)
        for ack in acks:
            if ack.get("outcome_sig") not in signatures.get(ack.get("id"), ()):
                raise IdentityError("inbox has an acknowledgment without a signed outcome")

    def run(self, now: float | None = None) -> PassReport:
        now = self.clock() if now is None else now
        report = PassReport()
        with store.lock(self.paths.state / "collect.lock"):
            try:
                report.failures.extend(self.collect(now))
                self._check_acks()
                events = [self._pending_event(event) for event in self.inbox.pending()]
            except Exception as exc:
                events = []
                report.failures.append(f"collect: {exc}")
            relations, _ = self.tracker.layout()
        if not report.failures:
            self._route(router.batches(events, relations), report, now)
        for failure in report.failures:
            self.record.add("failure", {"error": failure}, now)
        self._stamp(report, now)
        return report

    def _route(self, groups: dict, report: PassReport, now: float) -> None:
        # Reserve families before giving their events to the gate. Refresh pending IDs after each lock.
        with ExitStack() as locks:
            choices, work, contexts = [], [], {}
            for family, events in groups.items():
                if not locks.enter_context(router.lock_family(self.paths.locks, family)):
                    report.busy.extend(e.id for e in events)
                    continue
                acked = self.inbox.acked()
                for event in events:
                    if event.id in acked:
                        continue
                    issue = router.subject(event)
                    try:
                        if row := self.tables.settled(event.id):
                            self._ack(row)
                            report.handled.append(event.id)
                        elif duty := self._direct(event):
                            work.append((family, event, duty))
                        else:
                            key = (family, issue)
                            if key not in contexts:
                                contexts[key] = self._context(issue, family, [])
                            if event.kind == "issue_opened" and contexts[key]["item"]["state"] == "closed":
                                self._finish("router", issue, [event],
                                             {event.id: "The issue is already closed."}, report, now)
                            else:
                                choices.append((family, event))
                    except Exception as exc:
                        report.failures.append(f"{event.id}: {exc}")
            if choices:
                try:
                    report.gate_calls += 1
                    work.extend(self._gate(choices, contexts, report, now))
                except Exception as exc:
                    report.failures.append(f"gate: {exc}")
            queued = defaultdict(list)
            for family, event, duty in sorted(work, key=lambda task: router.ORDER.get(task[1].kind, 2)):
                queued[family, router.subject(event), duty].append(event)
            for (family, issue, duty), events in queued.items():
                try:
                    self._run_duty(duty, issue, family, events, report, now)
                except Exception as exc:
                    report.failures.append(f"{duty} on {issue or 'message'}: {exc}")

    def _direct(self, event: Event) -> str | None:
        if event.kind == "answer":
            duty = event.data["duty"]
            if duty not in self.duties:
                raise config_mod.ConfigError(f"answer has no duty file for {duty!r}")
            return duty
        return self.config.routes.get(event.kind)

    def _context(self, issue: str, family: tuple[str, ...], events: list[Event]) -> dict:
        return {"events": [e.to_row() for e in events],
                "item": self._issue_summary(issue) if issue else None,
                "family": [self._issue_summary(i) for i in family if i and i != issue],
                "wait_rows": self.tables.waits(issue) if issue else [],
                "owner": self.tables.owner(issue) if issue else None,
                "note": self.tables.note(issue) if issue else None}

    def _issue_summary(self, issue: str) -> dict:
        data = self.tracker.get(issue)
        return {**{key: data[key] for key in ("id", "title", "labels", "state", "assignees")},
                "body": data.get("body", ""),
                "comments": [{"author": c.get("author"), "text": c["text"]} for c in data["comments"]]}

    def _gate(self, choices: list, contexts: dict, report: PassReport, now: float) -> list:
        data = {"events": [{"event": e.to_row(), **{key: value for key, value in
                            contexts[family, router.subject(e)].items() if key != "events"}}
                           for family, e in choices],
                "duties": {key: content.splitlines()[0] for key, content in self.duties.items()},
                "owners": self.config.owners}
        messages = self._start_messages("gate", gate.PROMPT, data, now)
        reply = self._call("gate", messages, [], now)
        if reply.tool_calls:
            raise ModelError("the gate cannot call tools")
        decisions = gate.decisions(reply.content, [e for _, e in choices], self.duties,
                                   self.config.owners, self.config.review_duty)
        self.record.add("gate_decisions", decisions, now)
        work = []
        for family, event in choices:
            action, value = decisions[event.id]
            if action == "no_change":
                self._finish("gate", router.subject(event), [event], {event.id: "No change."}, report, now)
            elif action == "other":
                routed = replace(event, data={**event.data, "route_owner": value})
                work.append((family, routed, self.config.report_duty))
            else:
                work.append((family, event, value))
        return work

    def _run_duty(self, duty: str, issue: str, family: tuple[str, ...], events: list[Event],
                  report: PassReport, now: float) -> None:
        active, settled = [], {}
        for event in events:
            if event.kind == "due" and not self.tables.waiting(event.data["wait"]["id"]):
                settled[event.id] = "The wait is already closed."
            elif event.kind == "open_write" and self.journal.entry(event.data["journal_id"])["end"] is not None:
                settled[event.id] = "The journal entry is already closed."
            else:
                active.append(event)
        if settled:
            self._finish("router", issue, [e for e in events if e.id in settled], settled, report, now)
        if not active:
            return
        context = self._context(issue, family, active)
        report.runs += 1
        tools = Toolbox(self, duty, issue, {e.id: e for e in active}, now)
        messages = self._start_messages(duty, self.preamble + "\n\n" + self.duties[duty], context, now)
        specs, failures = tools.specs(), []
        while tools.outcomes.keys() != tools.events.keys():
            reply = self._call(duty, messages, specs, now)
            if not reply.tool_calls:
                break
            tools.validate(reply.tool_calls)
            messages.append({
                "role": "assistant", "content": reply.content or None,
                "tool_calls": [{"id": call.id, "type": "function", "function": {
                    "name": call.name, "arguments": json.dumps(call.arguments, ensure_ascii=False),
                }} for call in reply.tool_calls],
            })
            batch_failed = False
            for call in reply.tool_calls:
                if batch_failed:
                    result = {"ok": False, "error": "An earlier tool call in this reply failed."}
                else:
                    try:
                        result = {"ok": True, "result": tools.apply(call)}
                    except Exception as exc:
                        failures.append(f"{call.name}: {exc}")
                        result = {"ok": False, "error": str(exc)}
                        batch_failed = True
                self.record.add("tool", {"duty": duty, "name": call.name,
                                         "arguments": call.arguments, "result": result}, now)
                messages.append({"role": "tool", "tool_call_id": call.id,
                                 "content": json.dumps(result, ensure_ascii=False)})
                store.crashpoint("run:after_tool")
        if failures:
            raise ToolFailure("\n".join(failures))
        if tools.outcomes.keys() != tools.events.keys():
            raise ToolFailure("the model stopped before it could settle every offered event")
        for event in active:
            if event.kind == "open_write":
                self.journal.end(event.data["journal_id"], ok=False,
                                 error=f"Outcome unknown after restart. {tools.outcomes[event.id]}")
        self._finish(duty, issue, active, tools.outcomes, report, now, tools.waiting, tools.ticket_note)

    def _start_messages(self, duty: str, prompt: str, context: dict, now: float) -> list[dict]:
        self.record.add("model_input", {"duty": duty, "input": context}, now)
        return [{"role": "system", "content": prompt},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)}]

    def _call(self, duty: str, messages: list[dict], tools: list[dict], now: float) -> Reply:
        try:
            reply = self.model.complete(messages, tools, duty=duty)
        except Exception:
            self.record.add("model_call", {"duty": duty, "status": "failed"}, now)
            raise
        self.record.add("model_call", {"duty": duty, "model": reply.model, "usage": reply.usage,
                                       "reply": reply.content, "tools": [vars(c) for c in reply.tool_calls]}, now)
        return reply

    def _finish(self, duty: str, issue: str, events: list[Event], outcomes: dict[str, str],
                report: PassReport, now: float, wait: tuple | None = None, note: str | None = None) -> None:
        rows = {}
        for event in events:
            outcome = {"event_id": event.id, "outcome": outcomes[event.id], "duty": duty,
                       "steward": self.config.name, "status": "handled", "at": now, "dry_run": self.dry_run}
            rows[event.id] = {"outcome": outcome, "sig": self.signer.sign(outcome)}
        self.tables.finish(issue, events, wait, note, rows)
        store.crashpoint("run:after_settlement")
        for eid, row in rows.items():
            self._ack(row)
            report.handled.append(eid)

    def _ack(self, row: dict) -> None:
        outcome, sig = row["outcome"], row["sig"]
        if not self.signer.verify(outcome, sig):
            raise IdentityError("settlement has no valid signature")
        logged = store.read(self.paths.outcomes)
        if logged.bad_lines:
            raise IdentityError("outcome log has unreadable rows")
        if row not in logged.rows:
            store.append(self.paths.outcomes, row)
        store.crashpoint("settle:after_outcome")
        self.inbox.ack(outcome["event_id"], sig)

    def _stamp(self, report: PassReport, now: float) -> None:
        pending = self.inbox.pending()
        with store.lock(self.paths.state / "stamp.lock"):
            store.write_atomic(self.paths.stamp, json.dumps({
                "at": now, "ok": report.ok, "failures": report.failures, "runs": report.runs,
                "pending": len(pending), "oldest_pending_at": min((e.at for e in pending), default=None),
            }, indent=2) + "\n")
