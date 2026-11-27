# Implementation details

## History and summaries

Give each role a private state directory and a single writer. `messages.jsonl`
assigns each message a permanent zero-based ID. It holds the original text,
kind and date. `tree.jsonl` holds completed summaries. Both files take new rows
only, with a flush and sync for each row. If an incomplete record is found on
reopen, the reader stops and reports it.

A node labeled `start+count` covers `count` messages from `start`. The count is
a power of two and the start is a multiple of that count. A new message queues a
leaf. Two completed siblings queue their parent. Text that fits the node target
goes straight into the tree. The compactor sends longer text to a separate
summarizer with the source text and a compact view of nearby context. A failed
summary stays pending and gets another attempt on the next compaction drain.

The summarizer calls `submit(line)`. The ruler measures UTF-8 bytes and returns
the count, the head that fits and a request to rewrite. It leaves decisions
about what to keep to the model. A prompt that suggested dropping whole items
lowered coverage from 0.71 to 0.60, measured in production. The production ruler
uses a 512-byte target and stops after 24 refusals, keeping the shortest
submission at that point. It uses the actual size of that submission when
measuring the view.

## Saved views and model inputs

`view.json` stores the turn view, the compactor view and whether each is in a
shrink batch. Both cover the log from oldest to newest. The turn view grows to
128,000 bytes and then merges back toward 64,000. The compactor uses 32,000 and
16,000 bytes. A merge in the turn view also starts a compactor-view batch.
Each append and completed node lets a pending batch continue.

For two sibling lines of width `w` ending at message `end` (inclusive), their
priority is `(message_count - end) / w`. Choose the highest priority among pairs
whose parent exists. Ties go to the oldest pair. Save the revised layout
atomically. On startup, load that layout and append only the uncheckpointed
suffix. If the saved layout is missing for existing history, restore it from
backup. Replaying the log would choose merges against a different set of ready
nodes and change the cached prefix.

The Python compactor drains ready work serially. If missing summaries prevent a
batch from shrinking far enough, the model sees a byte-limited suffix and a
pointer to the omitted history. `zoom(start, count)` still reaches all logged
messages. For a summary span it returns the two child lines, including
placeholders for pending summaries. For a leaf it returns the exact message.

`Chat` takes a factory for the async turn model and callables for rules, startup
memory, date and device. The model receives a `Turn` and `Tools`.
Pass `Turn.system` and `Turn.input` separately to the provider. This package
leaves cache controls to the model adapter. The prompt contains a snapshot of
the startup memory. The rules hash covers the stable rules and excludes that
snapshot. The host can use files for both rule sources. An embedded host can
call `refresh()` to replace the idle model runtime. A process supervisor can
pass a restart callback to `refresh(restart_process=...)`, which leaves the
running process's system prompt fixed and reopens the same history on restart.

```python
from pathlib import Path

from steward import Chat, Incoming, Memory

def summarize(task, submit):
    submit(f"Notes for {task.span.label}")

async def reply(turn, tools):
    return f"Recorded {len(turn.messages)} message(s)."

async def run():
    memory = Memory(Path("state/ops"), summarize)
    chat = Chat("ops", memory, rules=lambda: "Handle operations.", model_factory=lambda: reply)
    return await chat.receive(Incoming("Check the queue."))
```

## Transport and authority

- **Bus.** Implement `Bus` for the local transport and poll one `Bridge` per chat.
  Each delivery has an ID unique within its transport namespace. The bridge logs
  `[bus @from #id intent] text` as a work message. It acknowledges the batch and
  can listen again only after the turn ends. A transport should retain deliveries
  through acknowledgment. A redelivery with the same ID is skipped if the chat
  already logged it. If a model fails after intake, inspect the recorded turn
  before resuming work. A replay does not rerun tools. `LocalBus` is an in-memory
  implementation for the demo and tests.
- **Tracker.** A host HTTP handler passes a raw UTF-8 JSON body and its hex
  HMAC-SHA256 signature to `TrackerWebhook.receive`. Use an integer
  `timestamp_ms` in milliseconds since the Unix epoch and an object in `data`.
  The signature covers the raw bytes. The receiver accepts timestamps within
  one minute of receipt in either direction. It journals the verified body
  before issuing an HTTP POST. The handler at the destination calls
  `TrackerInbox.receive` with the method, headers and body. Return a success
  status only after that call returns. Use separate signing and bearer
  credentials. The inbox checks the bearer and uses the body digest to
  deduplicate work messages. The forwarding journal records successful
  deliveries in a separate receipt log. Call `retry_pending()` to forward
  verified events that have no receipt. This uses the recorded verification
  even after the arrival window closes.
- **Wake rules.** The default policy uses `type`, `action`, `actor`, `data` and
  an optional `changed` object. Issue creation, routing to the role or operator,
  and closure can wake the chat. Operator replies and comments flagged as
  questions or approval requests can wake it too. Routine updates, progress
  and the chat's own actions go into memory. A host can supply its own
  `should_wake` function. Each accepted event gets one message.
- **Alarm feed.** `AlarmFeed.poll()` reads complete rows after a saved byte
  offset, starting at the beginning on first use. It sends those rows together
  and advances the cursor only when the bus reports acceptance. Use a durably
  queued bus for a live feed. A crash after send and before cursor save can
  repeat a batch. A partial last row stays unread until it has a newline.
- **Actions.** Register each tool action with an effect. The trusted host
  decides whether the operator approved a protected call, with the action and
  arguments available to the approval callback. Routine actions run without
  that callback. Return an `Outcome` with what happened and how to undo it.
  Tool calls and results are written to the same conversation log. A send
  through the bus uses the role's identity.

Live applications supply their own HTTP handlers, process supervision, durable
bus adapter and model adapters. The demo uses the same interfaces in one
process with scripted models and an in-process POST adapter.
