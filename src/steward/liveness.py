"""Check the last pass without opening a tracker or calling a model."""

from __future__ import annotations

import json
import math

from .config import Config


def check(config: Config, now: float) -> tuple[int, list[str]]:
    path = config.state_dir / "stamp.json"
    try:
        stamp = json.loads(path.read_text(encoding="utf-8"))
        age = now - stamp["at"]
        oldest = stamp.get("oldest_pending_at")
        pending_age = None if oldest is None else now - oldest
        if (type(stamp["ok"]) is not bool or type(stamp["pending"]) is not int
                or not math.isfinite(age)
                or (pending_age is not None and not math.isfinite(pending_age))):
            raise ValueError("invalid pass data")
        failures = stamp["failures"]
        if not isinstance(failures, list) or any(not isinstance(f, str) for f in failures):
            raise ValueError("invalid pass failures")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return 3, [f"cannot read {path}: {exc}"]
    lines = [f"last pass {age:.0f} s ago, ok={stamp['ok']}, pending={stamp['pending']}"]
    lines.extend(f"failure: {failure}" for failure in failures)
    if pending_age is not None:
        lines.append(f"oldest pending event: {pending_age:.0f} s")
    code = 0 if stamp["ok"] else 1
    for observed, name in ((age, "liveness_pass_age_seconds"), (pending_age, "liveness_pending_age_seconds")):
        limit = config.limits.get(name)
        if observed is not None and limit is not None and observed > limit.value:
            code = 1
            lines.append(f"{name} exceeded: {observed:g} s (source: {limit.source})")
    return code, lines
