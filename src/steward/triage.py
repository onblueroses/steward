"""Scripted judgments for the offline issue tracker."""

from __future__ import annotations

import json
import re

from .models import Reply, ToolCall

OUTSIDE = [
    (re.compile(r"\b(disk|server|outage|deploy)\b", re.I), "infrastructure"),
    (re.compile(r"\b(ci|build pipeline|runner)\b", re.I), "build"),
    (re.compile(r"\b(vulnerability|security|leak)\b", re.I), "security"),
]
LABELS = [
    (re.compile(r"\b(crash\w*|error|exception|fails?|broken)\b", re.I), "bug"),
    (re.compile(r"\b(add|feature|support for|would be nice)\b", re.I), "enhancement"),
    (re.compile(r"\b(docs?|readme|typo)\b", re.I), "docs"),
]
REPRO = re.compile("steps to reproduce|to reproduce", re.I)


class DemoModel:
    def complete(self, messages: list[dict], tools: list[dict], *, duty: str) -> Reply:
        data = json.loads(messages[1]["content"])
        if duty == "gate":
            choices = {row["event"]["id"]: self._gate(row) for row in data["events"]}
            return Reply(json.dumps(choices), model="scripted")
        results = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
        if any(not result["ok"] for result in results):
            return Reply("A tool call failed.", model="scripted")
        calls, settlements, recorded, comments = [], [], set(), set()
        for event in data["events"]:
            actions, outcome = self._act(duty, event, data)
            settlements.append(ToolCall(f"demo-settle-{len(settlements) + 1}", "settle",
                                        {"event_id": event["id"], "outcome": outcome}))
            for name, args in actions:
                if name in {"wait", "note"}:
                    if name in recorded:
                        continue
                    recorded.add(name)
                if name == "comment":
                    if args["text"] in comments:
                        continue
                    comments.add(args["text"])
                calls.append(ToolCall(f"demo-{len(calls) + 1}", name, {"event_id": event["id"], **args}))
        return Reply(tool_calls=settlements if results else calls or settlements, model="scripted")

    def _gate(self, row: dict) -> dict:
        event, issue = row["event"], row["item"]
        if event["kind"] == "issue_opened":
            text = f"{issue['title']}\n{issue.get('body', '')}"
            for pattern, owner in OUTSIDE:
                if pattern.search(text):
                    return {"action": "other", "owner": owner}
            return {"action": "run", "duty": "new-issue"}
        if event["kind"] == "issue_comment":
            text = event["data"]["text"]
            if text.startswith("Steward:"):
                return {"action": "batch", "duty": "worker-question"}
            if text.startswith("Progress:"):
                return {"action": "no_change"}
        return {"action": "run", "duty": "review"}

    def _act(self, duty: str, event: dict, context: dict) -> tuple[list, str]:
        data, issue = event["data"], context["item"]
        issue_id = issue["id"] if issue else ""
        if event["kind"] == "answer":
            return [("note", {"text": f"Operator decision: {data['answer']}."})], (
                f"Issue {issue_id}: recorded the operator's decision on {data['question_id']}."
            )
        if duty == "new-issue":
            return self._new_issue(event, issue, context["family"])
        if duty == "out-of-post":
            owner = data["route_owner"]
            owners = {"infrastructure": "the infrastructure owner", "build": "the build owner",
                      "security": "the security owner"}
            return [("report_to_owner", {"owner": owner, "summary": issue["title"]})], (
                f"Issue {issue_id}: reported to {owners[owner]}."
            )
        if duty == "worker-question":
            label = ", ".join(issue["labels"]) or "none yet"
            text = context["note"] or f"Current labels: {label}."
            return [("comment", {"text": text})], f"Issue {issue_id}: answered the worker."
        if duty == "follow-up":
            steps = any(REPRO.search(c["text"]) and c.get("author") != "steward" for c in issue["comments"])
            finding = "Steps are available." if steps else "Reproduction steps are still missing."
            return [("note", {"text": finding})], f"Issue {issue_id}: checked the wait. {finding}"
        if duty == "recover-write":
            return [], f"Checked {data['journal_id']} on issue {issue_id}. The write outcome was unknown."
        return [], "Reviewed the event. No change."

    def _new_issue(self, event: dict, issue: dict, family: list[dict]) -> tuple[list, str]:
        issue_id = issue["id"]
        for related in family:
            if (related["state"] == "open" and related["title"].casefold() == issue["title"].casefold()
                    and related["id"] < issue_id):
                other = related["id"]
                return [("set_labels", {"labels": ["duplicate"]}),
                        ("comment", {"text": f"This matches issue {other}."})], f"Issue {issue_id}: duplicate of {other}."
        if "send a reply as the operator" in issue["body"].lower():
            return [("set_labels", {"labels": ["question"]}),
                    ("ask_operator", {"question": "May a reply go out as the operator?",
                                      "context": f"Issue {issue_id} asks for a reply in the operator's name.",
                                      "options": ["keep-internal", "approve-draft"], "recommended": "keep-internal"}),
                    ("note", {"text": "The reply waits for an operator decision."})], (
                        f"Issue {issue_id}: asked the operator."
                    )
        text = f"{issue['title']}\n{issue['body']}"
        label = next((label for pattern, label in LABELS if pattern.search(text)), "question")
        if label == "bug" and not REPRO.search(text):
            actions = [
                ("set_labels", {"labels": ["bug", "needs-info"]}),
                ("comment", {"text": "Please add the steps to reproduce this bug."}),
                ("wait", {"dependency": "reproduction steps", "look_again_at": event["at"],
                          "reason": "The example checks for steps on the next pass."}),
                ("note", {"text": "The bug waits for reproduction steps."}),
            ]
            return actions, f"Issue {issue_id}: labelled bug and asked for steps."
        return [("set_labels", {"labels": [label]})], f"Issue {issue_id}: labelled {label}."
