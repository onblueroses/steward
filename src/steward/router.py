"""Route one inbox snapshot and exclude other runs on the same issue family."""

from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import store
from .inbox import Event

# Recovery precedes new work. An answer can satisfy a wait before a due run starts.
ORDER = {"open_write": 0, "answer": 1, "due": 3}


def subject(event: Event) -> str:
    if event.kind == "open_write":
        return event.data.get("issue_id") or event.data["target"]
    return event.data.get("issue_id") or event.data.get("about", {}).get("issue_id") or ""


def families(relations: dict[str, list[str]]) -> dict[str, tuple[str, ...]]:
    links = defaultdict(set)
    for issue, related in relations.items():
        for item in related:
            links[issue].add(item)
            links[item].add(issue)
    result = {}
    for issue in relations:
        if issue in result:
            continue
        seen, todo = set(), {issue}
        while todo:
            item = todo.pop()
            seen.add(item)
            todo.update(links[item] - seen)
        family = tuple(sorted(seen.intersection(relations)))
        result.update(dict.fromkeys(family, family))
    return result


def batches(events: list[Event], relations: dict[str, list[str]]) -> dict[tuple[str, ...], list[Event]]:
    index = families(relations)
    groups = defaultdict(list)
    for event in sorted(events, key=lambda e: (ORDER.get(e.kind, 2), e.at)):
        issue = subject(event)
        groups[index.get(issue, (issue,))].append(event)
    return dict(groups)


@contextmanager
def lock_family(directory: Path, family: tuple[str, ...]):
    # One lock per member makes related families contend even if a relation changed.
    with ExitStack() as locks:
        for issue in family:
            path = directory / store.digest(issue)
            if not locks.enter_context(store.lock(path, blocking=False)):
                yield False
                return
        yield True
