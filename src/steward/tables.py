"""Current facts for fresh runs. SQLite commits changes to waits and notes together."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .inbox import Event

SCHEMA = """
create table if not exists wait_ledger (
    id text primary key, issue_id text not null, dependency text not null,
    since real not null, look_again_at real not null, reason text not null,
    active integer not null default 1
);
create table if not exists owner_index (
    issue_id text primary key, source text not null, senders text not null
);
create table if not exists settlements (
    event_id text primary key, signed_row text not null
);
create table if not exists ticket_notes (
    issue_id text primary key, text text not null
);
"""


class Tables:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def index_owners(self, source: str, owners: dict[str, list[str]], *, refresh: bool = False) -> None:
        with self.db:
            if refresh:
                self.db.execute("delete from owner_index where source = ?", (source,))
            self.db.executemany(
                "insert into owner_index values (?, ?, ?) on conflict(issue_id)"
                " do update set source=excluded.source, senders=excluded.senders",
                [(issue, source, json.dumps(owner)) for issue, owner in owners.items()],
            )

    def owner(self, issue_id: str) -> dict | None:
        row = self.db.execute("select * from owner_index where issue_id = ?", (issue_id,)).fetchone()
        return {**row, "senders": json.loads(row["senders"])} if row else None

    def note(self, issue_id: str) -> str | None:
        row = self.db.execute("select text from ticket_notes where issue_id = ?", (issue_id,)).fetchone()
        return row["text"] if row else None

    def waits(self, issue_id: str | None = None) -> list[dict]:
        sql = "select * from wait_ledger where active = 1"
        args = ()
        if issue_id is not None:
            sql += " and issue_id = ?"
            args = (issue_id,)
        return [dict(row) for row in self.db.execute(sql + " order by look_again_at, id", args)]

    def due(self, now: float) -> list[dict]:
        return [dict(row) for row in self.db.execute(
            "select * from wait_ledger where active = 1 and look_again_at <= ? order by look_again_at, id",
            (now,),
        )]

    def waiting(self, wait_id: str) -> bool:
        return self.db.execute("select 1 from wait_ledger where id = ? and active = 1",
                               (wait_id,)).fetchone() is not None

    def settled(self, event_id: str) -> dict | None:
        row = self.db.execute("select signed_row from settlements where event_id = ?", (event_id,)).fetchone()
        return json.loads(row["signed_row"]) if row else None

    def finish(self, issue_id: str, events: list[Event], wait: tuple | None,
               note: str | None, rows: dict[str, dict]) -> None:
        with self.db:
            for event in events:
                if event.kind == "due":
                    self.db.execute("update wait_ledger set active = 0 where id = ?",
                                    (event.data["wait"]["id"],))
                elif event.kind == "answer":
                    self.db.execute("update wait_ledger set active = 0 where issue_id = ? and dependency = ?",
                                    (issue_id, event.data["question_id"]))
            if wait is not None:
                self.db.execute(
                    "insert or ignore into wait_ledger (id, issue_id, dependency, since, look_again_at, reason)"
                    " values (?, ?, ?, ?, ?, ?)", wait,
                )
            if note is not None:
                self.db.execute(
                    "insert into ticket_notes values (?, ?) on conflict(issue_id) do update set text=excluded.text",
                    (issue_id, note),
                )

            self.db.executemany(
                "insert into settlements values (?, ?)",
                [(eid, json.dumps(row)) for eid, row in rows.items()],
            )
