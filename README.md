# Steward

Steward gives each role a long-lived conversation with its own memory. An operations
chat can ask a partner chat for a handoff while a tracker chat keeps a record of
changes. Each role picks up the same conversation after a restart.

Every message is kept verbatim in an append-only log. A separate model builds a
binary tree of summaries, with a target of 512 UTF-8 bytes per node. Each turn gets
a bounded view with more detail for recent messages. The `zoom` tool opens a
summary into its children and reaches the original message. The memory design comes
from [Victor Taelin's UniiChat gist](https://gist.github.com/VictorTaelin/91837951a5ce5b38f341ec1ba1df6449).

## Offline demo

Requires Python 3.11–3.14. The package uses the standard library at runtime.
Pass a new or empty directory to the demo.

```sh
uv run steward demo /tmp/steward-demo
```

```text
Roles: ops, tracker, partner
Ruler refused 65 bytes. The next submission fit.
Saved view: 0+4, 4+1, 5+1, 6+1, 7+1
Zoom 0+4 to 0+1: Checked the queue. The next review follows the handoff. Keep the original notes.
Bus round trip: Handoff confirmed.
Idle rules reload: yes
Alarms: 1 accepted, 1 marked for review
Tracker: 1 work message, 0 turns
```

The first view line covers four messages. The four later lines each cover one.
The demo uses smaller byte marks to show a full compaction batch in a short run.

## How a role works

- A model gets a fixed system prompt for the lifetime of its runtime. The history
  view comes next, then the current date, device and incoming messages. When the
  rule hash changes, the refresher replaces an idle runtime. A busy turn
  finishes first. A change to the startup memory alone leaves the runtime in place.
- A bus bridge passes an addressed batch to the chat and waits for the turn to
  finish before it listens again. The chat answers through its own send tool.
- The tracker webhook checks the signature and age, writes the event to disk,
  then forwards it with a bearer credential. The tracker chat records one
  `work` message per event. Wake rules let routine changes stay in memory.
  The alarm feed advances its cursor after the bus accepts the batch.
- Chats do their own work and report what they did and how to undo it. They ask
  the operator first before spending money, sending messages as the operator to
  other people, or destroying something with no backup.

See [implementation details](docs/details.md) for model and transport interfaces,
saved state, and retry behavior.

## Earlier designs

- The resident agent was replaced by fresh duty runs because keeping its memory resident cost too much for the work it did.
- Fresh duty runs were replaced because their gates, approvals and review steps grew into more process than the work needed. A few chats that talk over a bus and ask in chat do the same work more simply.

Both designs are in the Git history.
