"""Authenticated tracker delivery and a receipt-based alarm cursor."""

import asyncio
import hashlib
import hmac
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .bus import Bus
from .chat import Chat, Incoming
from .storage import append_row, read_rows, save_json

TRACKER_WINDOW_MS = 60_000  # The webhook contract permits one minute of clock skew.


class FeedError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _event(body: bytes) -> dict:
    try:
        event = json.loads(body.decode())
    except ValueError as error:
        raise FeedError(400, "Invalid event JSON") from error
    if (not isinstance(event, dict) or not isinstance(event.get("data"), dict) or
            type(event.get("timestamp_ms")) is not int):
        raise FeedError(400, "Expected an event object with data and an integer timestamp_ms")
    if not isinstance(event.get("changed", {}), dict):
        raise FeedError(400, "Expected changed fields as an object")
    return event


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


async def http_post(request: Request) -> None:
    def send() -> None:
        # Keep the bearer scoped to the configured receiver, including on redirects.
        with build_opener(_NoRedirect()).open(request):
            pass

    await asyncio.to_thread(send)


class TrackerWebhook:
    """Verify the raw bytes, commit the journal and forward outstanding events."""

    def __init__(
        self,
        journal: Path,
        *,
        secret: bytes,
        target: str,
        bearer: str,
        post: Callable[[Request], Awaitable[None]] = http_post,
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
    ):
        if not secret or not bearer or not bearer.isascii():
            raise ValueError("A signing secret and an ASCII bearer are required")
        journal.parent.mkdir(parents=True, exist_ok=True)
        self.journal = journal
        self.receipts = journal.with_suffix(".receipts.jsonl")
        self._secret = secret
        self._target = target
        self._bearer = bearer
        self._post = post
        self._clock_ms = clock_ms
        self._events = {row["digest"]: row["body"] for row in read_rows(journal)}
        self._forwarded = {row["digest"] for row in read_rows(self.receipts)}
        self._lock = asyncio.Lock()

    async def receive(self, body: bytes, signature: str) -> None:
        expected = hmac.digest(self._secret, body, "sha256").hex()
        if not signature.isascii() or not hmac.compare_digest(signature, expected):
            raise FeedError(401, "Invalid event signature")
        event = _event(body)
        now = self._clock_ms()
        if abs(now - event["timestamp_ms"]) > TRACKER_WINDOW_MS:
            raise FeedError(400, "Event timestamp is outside the one-minute window")
        digest = hashlib.sha256(body).hexdigest()
        async with self._lock:
            if digest not in self._events:
                text = body.decode()
                append_row(self.journal, {"digest": digest, "received_ms": now, "body": text})
                self._events[digest] = text
            await self._forward(digest)

    async def _forward(self, digest: str) -> None:
        if digest in self._forwarded:
            return
        request = Request(
            self._target,
            data=self._events[digest].encode(),
            headers={"Authorization": f"Bearer {self._bearer}", "Content-Type": "application/json"},
            method="POST",
        )
        await self._post(request)
        append_row(self.receipts, {"digest": digest})
        self._forwarded.add(digest)

    async def retry_pending(self) -> None:
        """Replay verified journal rows even after their arrival window closes."""
        async with self._lock:
            for digest in self._events:
                await self._forward(digest)


def tracker_wake(event: dict, role: str) -> bool:
    data = event["data"]
    if event.get("actor") == role:
        return False
    match event.get("type"), event.get("action"):
        case "issue", "create":
            return True
        case "issue", "update":
            changed = event.get("changed", {})
            return (
                "route" in changed and data.get("route") in ("operator", role)
                or "state" in changed and data.get("state") in ("done", "canceled", "backlog")
            )
        case "comment", "create":
            return (
                not data.get("progress", False)
                and (event.get("actor") == "operator" or data.get("question") is True
                     or data.get("approval_needed") is True)
            )
        case _:
            return False


class TrackerInbox:
    def __init__(
        self,
        chat: Chat,
        bearer: str,
        *,
        should_wake: Callable[[dict, str], bool] = tracker_wake,
    ):
        if not bearer or not bearer.isascii():
            raise ValueError("An ASCII bearer is required")
        self.chat = chat
        self._authorization = f"Bearer {bearer}"
        self._should_wake = should_wake

    async def receive(self, method: str, headers: Mapping[str, str], body: bytes) -> None:
        if method != "POST":
            raise FeedError(405, "Expected POST")
        provided = next((value for key, value in headers.items() if key.lower() == "authorization"), "")
        if not provided.isascii() or not hmac.compare_digest(provided, self._authorization):
            raise FeedError(401, "Invalid event bearer")
        event = _event(body)
        digest = hashlib.sha256(body).hexdigest()
        message = Incoming(f"[tracker] {body.decode()}", "work", f"tracker:{digest}")
        if self._should_wake(event, self.chat.name):
            await self.chat.receive(message)
        else:
            self.chat.record(message)


class AlarmFeed:
    """Send complete new JSONL rows as one bus message."""

    def __init__(self, log: Path, cursor: Path, bus: Bus, recipient: str = "ops"):
        self.log = log
        self.cursor = cursor
        self.bus = bus
        self.recipient = recipient
        cursor.parent.mkdir(parents=True, exist_ok=True)

    def poll(self) -> int:
        offset = json.loads(self.cursor.read_text(encoding="utf-8")) if self.cursor.exists() else 0
        if type(offset) is not int or offset < 0:
            raise ValueError("Invalid alarm cursor")
        rows = []
        with self.log.open("rb") as stream:
            if offset > self.log.stat().st_size:
                raise ValueError("Alarm log is shorter than its saved cursor")
            stream.seek(offset)
            for raw in stream:
                if not raw.endswith(b"\n"):
                    break
                row = json.loads(raw)
                if not isinstance(row, dict):
                    raise ValueError("Expected a JSON object in the alarm log")
                rows.append(raw.decode().removesuffix("\n"))
                offset += len(raw)
        if not rows:
            return 0
        if not self.bus.send("alarms", self.recipient, "\n".join(rows), "inform"):
            return 0
        save_json(self.cursor, offset)
        return len(rows)
