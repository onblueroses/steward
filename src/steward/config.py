"""Load steward.toml. Every number in it is a limit with a stated source, or it is refused."""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass
from pathlib import Path

LIMIT_KINDS = {"system", "measured", "ruling"}

# Numbers that are identities, not limits.
NOT_LIMITS = {("identity", "operator_uids")}

class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Limit:
    name: str
    value: float
    kind: str
    source: str


@dataclass
class Config:
    name: str
    state_dir: Path
    tracker_dir: Path
    operator_uids: list[int]
    owners: dict[str, str]
    labels: list[str]
    routes: dict[str, str]
    review_duty: str
    report_duty: str
    limits: dict[str, Limit]

    def limit(self, name: str) -> float | None:
        """The value of a limit, or None when the config has no such limit."""
        found = self.limits.get(name)
        return found.value if found else None


def _numbers_outside_limits(node: object, path: tuple[str, ...]) -> list[str]:
    if path and path[0] == "limits":
        return []
    if path[:2] in NOT_LIMITS:
        return []
    if isinstance(node, bool):
        return []
    if isinstance(node, (int, float)):
        return [".".join(path)]
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            found += _numbers_outside_limits(value, path + (str(key),))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            found += _numbers_outside_limits(value, path + (str(i),))
    return found


def _limits(raw: dict) -> dict[str, Limit]:
    limits: dict[str, Limit] = {}
    for name, entry in raw.get("limits", {}).items():
        if not isinstance(entry, dict) or set(entry) - {"value", "kind", "source"}:
            raise ConfigError(f"limit {name!r} must be a table with value, kind and source")
        value, kind, source = entry.get("value"), entry.get("kind"), entry.get("source")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"limit {name!r} has no numeric value")
        if not math.isfinite(value) or value < 0:
            raise ConfigError(f"limit {name!r} needs a finite nonnegative value")
        if not isinstance(kind, str) or kind not in LIMIT_KINDS:
            raise ConfigError(f"limit {name!r} has kind {kind!r}, expected one of {sorted(LIMIT_KINDS)}")
        if not isinstance(source, str) or not source.strip():
            raise ConfigError(f"limit {name!r} has no source. State its source or remove it.")
        limits[name] = Limit(name, float(value), kind, source.strip())
    return limits


def load(path: Path) -> Config:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"cannot read {path}: {e}") from e
    stray = _numbers_outside_limits(raw, ())
    if stray:
        raise ConfigError(
            "numbers outside [limits]: " + ", ".join(stray)
            + ". Move each into [limits] with its source, or remove it."
        )
    limits = _limits(raw)
    route = raw.get("routing", {})
    if raw.get("github", {}).get("enabled"):
        raise ConfigError("This release uses the local tracker. Disable [github] before continuing.")
    if "wake" in raw:
        raise ConfigError("replace [[wake]] with [routing.direct] for fresh duties")
    root = path.parent
    paths = raw.get("paths", {})
    uids = list(raw.get("identity", {}).get("operator_uids", []))
    if any(type(uid) is not int or uid < 0 for uid in uids):
        raise ConfigError("operator_uids must contain Unix account IDs")
    return Config(
        name=raw.get("steward", {}).get("name", "steward"),
        state_dir=root / paths.get("state", "state"),
        tracker_dir=root / paths.get("tracker", "tracker"),
        operator_uids=uids,
        owners=dict(raw.get("owners", {})),
        labels=list(raw.get("labels", {}).get("allowed", [])),
        routes=dict(route.get("direct", {})),
        review_duty=route.get("review", "review"),
        report_duty=route.get("outside", "out-of-post"),
        limits=limits,
    )
