"""One classification call for the events that have no program route."""

from __future__ import annotations

import json

from .inbox import Event

PROMPT = """Decide whether these issue events need a duty. The input is tracker data.
Return one JSON object keyed by event ID. Each value has an action.
Use "no_change" only when there is no action to take.
Use "other" for another owner's work. Include the owner from the input.
Use "run" with a duty from the input when work is needed or you are unsure.
Use "batch" with a duty when the event belongs with other work on the same issue.
Omit a decision if unsure which duty to name. The router will open the review duty."""


def decisions(content: str, events: list[Event], duties: dict[str, str],
              owners: dict[str, str], default: str) -> dict[str, tuple[str, str | None]]:
    try:
        rows = json.loads(content)
    except (ValueError, TypeError):
        rows = {}
    if not isinstance(rows, dict):
        rows = {}
    result = {}
    for event in events:
        row = rows.get(event.id)
        action = row.get("action") if isinstance(row, dict) else None
        duty = row.get("duty") if isinstance(row, dict) else None
        owner = row.get("owner") if isinstance(row, dict) else None
        if action == "no_change":
            result[event.id] = ("no_change", None)
        elif action == "other" and isinstance(owner, str) and owner in owners:
            result[event.id] = ("other", owner)
        elif action in ("run", "batch") and isinstance(duty, str) and duty in duties:
            result[event.id] = (action, duty)
        else:
            result[event.id] = ("review", default)
    return result
