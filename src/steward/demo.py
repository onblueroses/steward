"""An offline example with three scripted role chats."""

import hashlib
import hmac
import json
from pathlib import Path
from urllib.request import Request

from .bus import Bridge, LocalBus
from .chat import Action, Chat, Effect, Incoming, Outcome, Tools, Turn
from .feeds import AlarmFeed, TrackerInbox, TrackerWebhook
from .memory import Compaction, Memory, Verdict
from .storage import append_row

DEMO_DATE = "2000-01-01T00:00:00+00:00"
DEMO_TIME_MS = 946_684_800_000


async def run_demo(directory: Path) -> str:
    bus = LocalBus("ops", "tracker", "partner")
    rules = {"ops": "Handle operations and alarms."}
    refusals: list[Verdict] = []
    calls: list[str] = []
    handoffs: list[str] = []
    alarm_actions: list[str] = []

    def summarize(task: Compaction, submit) -> None:
        if not refusals:
            refusals.append(submit("x" * (task.limit + 1)))
        submit(f"Checkpoint for {task.span.label}")

    def acknowledge(arguments) -> Outcome:
        alarm_actions.append(arguments["alarm"])
        return Outcome(f"Marked {arguments['alarm']} for review.", "Clear its review marker.")

    def role(name: str) -> Chat:
        async def turn(request: Turn, tools: Tools) -> str:
            calls.append(name)
            text = request.messages[0].text
            if name == "partner":
                tools.send("ops", "Handoff confirmed.", "reply")
                return "Confirmed the handoff."
            if text == "Check the handoff.":
                tools.send("partner", "Please confirm the handoff.", "request")
                return "Asked the partner chat to confirm."
            if text.startswith("[bus @partner"):
                handoffs.append(text.partition("] ")[2])
                return "Recorded the reply."
            if text.startswith("[bus @alarms"):
                outcome = tools.act("review", alarm="queue delayed")
                return f"{outcome.done} Undo. {outcome.undo}"
            if text.startswith("Zoom "):
                start, count = map(int, text.removeprefix("Zoom ").split("+"))
                tools.zoom(start, count)
                message = tools.zoom(start, 1)
                return message.text
            return "Reviewed the event."

        # Small marks force production's batch behavior to appear in a short demo.
        memory = Memory(
            directory / name, summarize, line_bytes=64,
            chat_marks=(110, 210), compaction_marks=(80, 160),
        )
        actions = {"review": Action(Effect.ROUTINE, acknowledge)} if name == "ops" else {}
        return Chat(
            name, memory, rules=lambda: rules.get(name, f"Handle {name} work."),
            model_factory=lambda: turn, clock=lambda: DEMO_DATE, send=bus.send, actions=actions,
        )

    ops, tracker, partner = (role(name) for name in ("ops", "tracker", "partner"))
    ops_bridge, partner_bridge = Bridge(ops, bus), Bridge(partner, bus)

    original = "Checked the queue. The next review follows the handoff. Keep the original notes."
    ops.record(Incoming(original, "note"))
    for item in ("queue", "clock", "disk", "workers", "alerts", "router", "handoff"):
        ops.record(Incoming(f"Routine {item} check completed.", "note"))
    spans = ops.memory.chat_view.lines
    coarse = next(span for span in spans if span.count > 1)
    sizes = ", ".join(span.label for span in spans)
    count = refusals[0].feedback.partition(" bytes")[0]
    zoomed = await ops.receive(Incoming(f"Zoom {coarse.label}"))

    await ops.receive(Incoming("Check the handoff."))
    await partner_bridge.poll()
    await ops_bridge.poll()

    rules["ops"] += "\nReview queue delays."
    reloaded = ops.refresh()

    alarms = directory / "alarms.jsonl"
    append_row(alarms, {"title": "queue delayed"})
    alarm_count = AlarmFeed(alarms, directory / "alarm-cursor.json", bus).poll()
    await ops_bridge.poll()

    journal = directory / "tracker-events.jsonl"
    secret, bearer = b"demo-secret", "demo-bearer"
    inbox = TrackerInbox(tracker, bearer)

    async def fake_post(request: Request) -> None:
        await inbox.receive(request.get_method(), dict(request.header_items()), request.data)

    webhook = TrackerWebhook(
        journal, secret=secret, target="https://tracker.invalid/events",
        bearer=bearer, post=fake_post, clock_ms=lambda: DEMO_TIME_MS,
    )
    event = json.dumps({
        "type": "issue", "action": "update", "data": {"state": "in progress"},
        "changed": {"state": "open"}, "timestamp_ms": DEMO_TIME_MS,
    }).encode()
    before = calls.count("tracker")
    await webhook.receive(event, hmac.new(secret, event, hashlib.sha256).hexdigest())
    wake_count = calls.count("tracker") - before
    work_count = sum(message.kind == "work" for message in tracker.memory.messages)

    return "\n".join((
        "Roles: ops, tracker, partner",
        f"Ruler refused {count} bytes. The next submission fit.",
        f"Saved view: {sizes}",
        f"Zoom {coarse.label} to {coarse.start}+1: {zoomed}",
        f"Bus round trip: {handoffs[0]}",
        f"Idle rules reload: {'yes' if reloaded else 'no'}",
        f"Alarms: {alarm_count} accepted, {len(alarm_actions)} marked for review",
        f"Tracker: {work_count} work message, {wake_count} turns",
    ))
