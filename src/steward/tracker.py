"""Read and update the fictional issue tracker used by the offline example."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Protocol

from . import store
from .inbox import Event, make_event
from .journal import Journal

ISSUE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
STEWARD_AUTHOR = "steward"


class TrackerError(Exception):
    pass


class Tracker(Protocol):
    def ingest(self, now: float) -> tuple[list[Event], list[str]]: ...
    source: str
    def layout(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]: ...
    def owners(self, issue_id: str) -> list[str]: ...
    def get(self, issue_id: str) -> dict: ...
    def labels(self, issue_id: str) -> list[str]: ...
    def comments(self, issue_id: str) -> list[dict]: ...
    def set_labels(self, issue_id: str, labels: list[str]) -> None: ...
    def add_comment(self, issue_id: str, comment: dict) -> None: ...
    def set_field(self, issue_id: str, field: str, value: str | list[str]) -> None: ...


class LocalTracker:
    source = "local"

    def __init__(self, root: Path, journal: Journal):
        self.dir = root / "issues"
        self._layout: dict = {}
        self._owners: dict = {}
        self.journal = journal

    def _path(self, issue_id: str) -> Path:
        if not isinstance(issue_id, str) or not ISSUE_ID.fullmatch(issue_id):
            raise TrackerError(f"bad issue id {issue_id!r}")
        return self.dir / f"{issue_id}.json"

    def _load(self, path: Path) -> tuple[dict, os.stat_result]:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, encoding="utf-8") as f:
                info = os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise TrackerError(f"{path.name} is not a regular issue file")
                issue = json.load(f)
        except FileNotFoundError as e:
            raise TrackerError(f"no issue file {path.name}") from e
        except (OSError, json.JSONDecodeError) as e:
            raise TrackerError(f"cannot read {path.name}: {e}") from e
        if not isinstance(issue, dict) or "title" not in issue:
            raise TrackerError(f"{path.name} is not an issue")
        issue.setdefault("labels", [])
        issue.setdefault("comments", [])
        issue.setdefault("state", "open")
        issue.setdefault("assignees", [])
        if not isinstance(issue["assignees"], list) or any(
            not isinstance(assignee, str) for assignee in issue["assignees"]
        ):
            raise TrackerError(f"{path.name} assignees must be a list of names")
        issue["id"] = path.stem
        return issue, info

    def get(self, issue_id: str) -> dict:
        return self._load(self._path(issue_id))[0]

    def labels(self, issue_id: str) -> list[str]:
        return list(self.get(issue_id)["labels"])

    def comments(self, issue_id: str) -> list[dict]:
        return list(self.get(issue_id)["comments"])

    def _save(self, issue_id: str, issue: dict, original: os.stat_result) -> None:
        store.write_atomic(self._path(issue_id), json.dumps(issue, indent=2, ensure_ascii=False) + "\n",
                           original=original)

    def set_labels(self, issue_id: str, labels: list[str]) -> None:
        self.set_field(issue_id, "labels", labels)

    def set_field(self, issue_id: str, field: str, value: str | list[str]) -> None:
        if field not in {"labels", "state", "assignees"}:
            raise TrackerError("author text cannot be edited")
        issue, original = self._load(self._path(issue_id))
        issue[field] = value
        self._save(issue_id, issue, original)

    def add_comment(self, issue_id: str, comment: dict) -> None:
        issue, original = self._load(self._path(issue_id))
        issue["comments"].append(comment)
        self._save(issue_id, issue, original)

    def layout(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        return self._layout, self._owners

    def owners(self, issue_id: str) -> list[str]:
        return self._assignees(self.get(issue_id))

    @staticmethod
    def _assignees(issue: dict) -> list[str]:
        return list(issue["assignees"]) if issue["state"] == "open" else []

    def ingest(self, now: float) -> tuple[list[Event], list[str]]:
        """Read issue events and collect any failures."""
        events: list[Event] = []
        failures: list[str] = []
        self._layout, self._owners = {}, {}
        if not self.dir.is_dir():
            return [], [f"tracker folder {self.dir} is missing"]
        written = {(entry["target"], store.digest(entry["intended"])) for entry in self.journal.writes()
                   if entry["kind"] == "comment" and not entry["dry_run"]}
        for path in sorted(self.dir.glob("*.json")):
            issue_id = path.stem
            try:
                issue, _ = self._load(path)
                related = issue.get("related", [])
                parent = issue.get("parent")
                if not isinstance(related, list) or any(not isinstance(i, str) for i in related):
                    raise TrackerError("related must be a list of issue IDs")
                if parent is not None:
                    if not isinstance(parent, str):
                        raise TrackerError("parent must be an issue ID")
                    related = [*related, parent]
                self._owners[issue_id] = self._assignees(issue)
                self._layout[issue_id] = related
            except (TrackerError, OSError) as e:
                failures.append(f"ingest {path.name}: {e}")
                continue
            snapshot = {"issue_id": issue_id, "title": issue["title"], "body": issue.get("body", "")}
            events.append(make_event("issue_opened", self.source, "demo-reporter", "reporter", now, snapshot,
                                     key=("local", "opened", issue_id)))
            for i, comment in enumerate(issue["comments"]):
                if (issue_id, store.digest(comment)) in written:
                    continue
                data = {"issue_id": issue_id, "index": i, "text": comment.get("text", ""),
                        "claimed_author": comment.get("author")}
                events.append(make_event("issue_comment", self.source, "demo-reporter", "reporter", now, data,
                                         key=("local", "comment", issue_id, i)))
        return events, failures


class SnapshotTracker:
    """A read-only tracker built from the issue snapshots in recorded events. Rehearsals use it.

    It has no adapter to the outside, so a rehearsal cannot reach a live tracker.
    """

    source = "recording"

    def __init__(self, events: list[Event]):
        self.issues: dict[str, dict] = {}
        for event in events:
            self.observe(event)

    def observe(self, event: Event) -> None:
        data = event.data
        if event.kind == "issue_opened":
            self.issues[data["issue_id"]] = {
                "id": data["issue_id"], "title": data["title"], "body": data.get("body", ""),
                "labels": data.get("labels", []), "comments": [], "state": data.get("state", "open"),
                "assignees": data.get("assignees", []), "related": data.get("related", []),
            }
        elif event.kind == "issue_comment" and data["issue_id"] in self.issues:
            self.issues[data["issue_id"]]["comments"].append({"author": event.sender, "text": data["text"]})

    def layout(self) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
        return ({key: issue["related"] for key, issue in self.issues.items()},
                {key: self.owners(key) for key in self.issues})

    def owners(self, issue_id: str) -> list[str]:
        return []

    def ingest(self, now: float) -> tuple[list[Event], list[str]]:
        return [], []

    def get(self, issue_id: str) -> dict:
        if issue_id not in self.issues:
            raise TrackerError(f"no issue {issue_id} in the recording")
        return json.loads(json.dumps(self.issues[issue_id]))

    def labels(self, issue_id: str) -> list[str]:
        return list(self.get(issue_id)["labels"])

    def comments(self, issue_id: str) -> list[dict]:
        return list(self.get(issue_id)["comments"])

    def set_labels(self, issue_id: str, labels: list[str]) -> None:
        raise TrackerError("a rehearsal sends no writes")

    def add_comment(self, issue_id: str, comment: dict) -> None:
        raise TrackerError("a rehearsal sends no writes")

    def set_field(self, issue_id: str, field: str, value: str | list[str]) -> None:
        raise TrackerError("a rehearsal sends no writes")
