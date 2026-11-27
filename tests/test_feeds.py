import asyncio
import hashlib
import hmac
import json

import pytest

from steward.bus import LocalBus
from steward.chat import Chat
from steward.feeds import AlarmFeed, FeedError, TrackerInbox, TrackerWebhook, tracker_wake
from steward.memory import Memory
from steward.storage import append_row, read_rows

NOW = 1_000_000
SECRET = b"demo-secret"
BEARER = "demo-bearer"
TARGET = "https://tracker.invalid/events"


def sign(body):
    return hmac.digest(SECRET, body, "sha256").hex()


def event_body(**changes):
    return json.dumps({
        "type": "issue", "action": "create", "data": {"title": "Review"},
        "actor": "operator", "timestamp_ms": NOW, **changes,
    }).encode()


@pytest.mark.parametrize(("signature_ok", "offset", "status"), [
    (False, 0, 401), (True, -60_001, 400), (True, 60_001, 400),
])
def test_webhook_rejects_bad_hmac_and_out_of_window_events(tmp_path, signature_ok, offset, status):
    async def reject_post(request):
        pytest.fail("Invalid event was forwarded")

    journal = tmp_path / "events.jsonl"
    webhook = TrackerWebhook(
        journal, secret=SECRET, bearer=BEARER, target=TARGET, post=reject_post, clock_ms=lambda: NOW,
    )
    body = event_body(timestamp_ms=NOW + offset)
    signature = sign(body) if signature_ok else "invalid"
    with pytest.raises(FeedError) as caught:
        asyncio.run(webhook.receive(body, signature))
    assert caught.value.status == status
    assert not journal.exists()


def test_tracker_persists_before_post_records_each_event_once_and_wakes_by_rule(tmp_path):
    async def scenario():
        turns = []

        async def model(turn, tools):
            turns.append(turn)
            return "Reviewed."

        chat = Chat(
            "tracker", Memory(tmp_path / "chat", lambda task, submit: submit("summary")),
            rules=lambda: "Track changes.", model_factory=lambda: model,
        )
        inbox = TrackerInbox(chat, BEARER)
        journal = tmp_path / "events.jsonl"
        posted = []

        async def post(request):
            method, headers, body = request.get_method(), dict(request.header_items()), request.data
            assert journal.exists()
            assert any(row["body"].encode() == body for row in read_rows(journal))
            assert headers["Authorization"] == "Bearer demo-bearer"
            posted.append(body)
            await inbox.receive(method, headers, body)

        hook = TrackerWebhook(
            journal, secret=SECRET, bearer=BEARER, target=TARGET, post=post, clock_ms=lambda: NOW,
        )
        quiet = event_body(action="update", changed={"state": "open"}, data={"state": "in progress"})
        with pytest.raises(FeedError) as caught:
            await inbox.receive("POST", {"Authorization": "Bearer demo-wrong"}, quiet)
        assert caught.value.status == 401
        assert not chat.memory.messages
        await hook.receive(quiet, sign(quiet))
        assert not turns
        assert len(chat.memory.messages) == 1 and chat.memory.messages[0].kind == "work"
        wake = event_body(timestamp_ms=NOW - 60_000)
        await hook.receive(wake, sign(wake))
        await hook.receive(wake, sign(wake))
        await inbox.receive("POST", {"authorization": f"Bearer {BEARER}"}, wake)
        assert posted == [quiet, wake]
        assert len(turns) == 1
        assert sum(row.kind == "work" for row in chat.memory.messages) == 2
        assert len(list(read_rows(journal))) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize(("changes", "expected"), [
    ({"actor": "tracker"}, False),
    ({"type": "comment", "actor": "worker", "data": {"question": True}}, True),
    ({"type": "comment", "actor": "worker", "data": {"progress": True}}, False),
    ({"action": "update", "changed": {"route": ""}, "data": {"route": "tracker"}}, True),
    ({"action": "update", "changed": {"state": "open"}, "data": {"state": "done"}}, True),
])
def test_tracker_wake_rules(changes, expected):
    assert tracker_wake(json.loads(event_body(**changes)), "tracker") is expected


def test_retry_pending_after_failed_forward_and_restart(tmp_path):
    async def scenario():
        journal = tmp_path / "events.jsonl"
        body = event_body()

        async def offline(request):
            raise OSError("offline")

        def hook(post, now):
            return TrackerWebhook(
                journal, secret=SECRET, bearer=BEARER, target=TARGET, post=post, clock_ms=lambda: now,
            )

        with pytest.raises(OSError, match="offline"):
            await hook(offline, NOW).receive(body, sign(body))
        posted = []

        async def online(request):
            posted.append(request.data)

        restarted = hook(online, NOW + 60_001)
        await restarted.retry_pending()
        await restarted.retry_pending()
        assert posted == [body]
        assert list(read_rows(restarted.receipts)) == [{"digest": hashlib.sha256(body).hexdigest()}]

    asyncio.run(scenario())


def test_alarm_cursor_waits_for_a_bus_receipt_and_leaves_partial_rows(tmp_path):
    log, cursor = tmp_path / "alarms.jsonl", tmp_path / "cursor.json"
    bus = LocalBus("ops")
    feed = AlarmFeed(log, cursor, bus, "missing")
    append_row(log, {"title": "queue delayed"})
    assert feed.poll() == 0
    assert not cursor.exists()
    feed.recipient = "ops"
    assert feed.poll() == 1
    offset = cursor.read_bytes()
    with log.open("ab") as stream:
        stream.write(b'{"title":"cleared"')
    assert feed.poll() == 0
    assert cursor.read_bytes() == offset
    with log.open("ab") as stream:
        stream.write(b"}\n")
    feed.recipient = "missing"
    assert feed.poll() == 0
    assert cursor.read_bytes() == offset
    feed.recipient = "ops"
    assert feed.poll() == 1
    assert feed.poll() == 0
    rows = asyncio.run(bus.listen("ops"))
    assert [json.loads(row.text)["title"] for row in rows] == ["queue delayed", "cleared"]
    assert all(row.sender == "alarms" for row in rows)
    assert json.loads(cursor.read_text()) == log.stat().st_size


def test_http_transport_posts_bearer_and_does_not_follow_redirects(tmp_path):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    from urllib.error import HTTPError

    requests = []

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            requests.append((self.path, self.headers["Authorization"], self.rfile.read(length)))
            self.send_response(302 if self.path == "/redirect" else 204)
            if self.path == "/redirect":
                self.send_header("Location", "/elsewhere")
            self.end_headers()

        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization"), b""))
            self.send_response(204)
            self.end_headers()

    with HTTPServer(("localhost", 0), Receiver) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            url = f"http://localhost:{server.server_port}"
            body = event_body()
            hook = TrackerWebhook(
                tmp_path / "posted.jsonl", secret=SECRET, bearer=BEARER,
                target=f"{url}/events", clock_ms=lambda: NOW,
            )
            asyncio.run(hook.receive(body, sign(body)))
            redirected = TrackerWebhook(
                tmp_path / "redirected.jsonl", secret=SECRET, bearer=BEARER,
                target=f"{url}/redirect", clock_ms=lambda: NOW,
            )
            with pytest.raises(HTTPError) as caught:
                asyncio.run(redirected.receive(body, sign(body)))
            assert caught.value.code == 302
            assert requests == [
                ("/events", f"Bearer {BEARER}", body),
                ("/redirect", f"Bearer {BEARER}", body),
            ]
        finally:
            server.shutdown()
            worker.join()
