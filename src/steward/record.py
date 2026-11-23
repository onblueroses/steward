"""The raw record is for audit, search and model usage reports."""

from __future__ import annotations

import re
from pathlib import Path

from . import store


class SearchError(Exception):
    pass


class Record:
    def __init__(self, path: Path):
        self.path = path

    def add(self, kind: str, body: dict, at: float) -> None:
        store.append(self.path, {"kind": kind, "at": at, "body": body})

    def entries(self) -> list[dict]:
        rows = store.read(self.path)
        if rows.bad_lines:
            raise SearchError(f"record lines {rows.bad_lines} do not parse")
        return rows.rows

    def search(self, pattern: str) -> list[str]:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            raise SearchError(f"bad pattern {pattern!r}: {e}") from e
        return [line for row in self.entries() if rx.search(line := store.canonical(row))]

    def usage(self) -> list[dict]:
        totals = {}
        for row in self.entries():
            if row["kind"] != "model_call":
                continue
            call = row["body"]
            key = (call["duty"], call.get("model") or "unspecified")
            total = totals.setdefault(key, {"duty": key[0], "model": key[1], "calls": 0})
            total["calls"] += 1
            for metric, value in call.get("usage", {}).items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    total[metric] = total.get(metric, 0) + value
        return [totals[key] for key in sorted(totals)]
