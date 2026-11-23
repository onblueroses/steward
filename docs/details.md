# Details

## One pass

1. The router collects tracker events, answers, due waits and interrupted writes. It saves them in the durable inbox.
2. The router groups the snapshot by connected issue family. A family includes parents, siblings and related issues.
3. The router locks each family it offers to the gate or a duty. An event on a busy family stays pending.
4. The program resumes saved settlements and handles known events, such as issues that are already closed. The gate classifies the remaining events in one call.
5. Each selected issue and duty gets one fresh run. The runner validates each reply before it applies the calls.
6. After a successful run, the runner saves signed outcomes and writes the acknowledgments. The pass then writes its stamp.

The gate can return `no_change`, select a duty, refer work to another owner or add an event to a batch. The router groups events for the same issue and duty. A missing or unclear choice opens the review duty. A failed gate call leaves its events pending.

Each duty starts a fresh run with its instructions and the facts for the current issue. The runner gives each tool result to the next model call in that run.

The run stops when the model settles every event or sends a reply with no tool calls. The tool loop has no configured cap. A tool failure or an unsettled event leaves the batch pending. The runner keeps the journal entries for tracker writes it sends.

Use a supervisor or feed hook to start the next pass. Schedule the earliest value from `steward next-due` as Unix seconds. An empty result means there is no active wait. Recheck the due time after a pass because a run can create or close a wait.

## Durable state

| File in `state/` | Contents |
|---|---|
| `inbox/events.jsonl` | One row per event ID. |
| `inbox/acks.jsonl` | One row per acknowledgment, with its outcome signature. |
| `duties.sqlite` | The wait ledger, owner index, ticket notes and signed settlements ready for acknowledgment. |
| `questions.sqlite` | Questions, options, the duty that asked and the operator's answer. |
| `journal.jsonl` | The state before each write, its intent and the result. |
| `outcomes.jsonl` and `reports.jsonl` | Signed outcomes and reports for other owners. |
| `record.jsonl` | Model inputs, replies, tool results and failures. |
| `families/` | Lock files. The operating system releases a lock when a process exits. |
| `stamp.json` | The last pass result and the age data for pending events. |

The inbox and logs use append and fsync. If an append leaves a torn line, the next append starts a new line. A pass reports a damaged inbox or outcome log as a failure.

A wait records the issue, the dependency, the next check time and the reason for that time. The due list emits one event per wait. A settled check closes the wait. A duty can record one replacement wait and one ticket note. If a wait refers to an operator question, the settled answer closes that wait.

The runner stores a signed settlement with the wait and note changes in one database transaction. It copies the signed outcome to the log before it acknowledges the event. If the runner stops between these steps, the next pass uses the saved settlement to acknowledge the event. It makes no model call for that event.

## The local tracker and its write checks

The demo uses fictional issues in local files. Use `parent` and `related` in these files to group related issues. An operator can answer a question with `steward answer`. The answer resumes the duty that asked.

The demo blocks changes to the labels, state and assignees of an open issue with an assignee. It checks for an assignee again before the write. A duty can append a comment. The runner uses the journal to avoid processing its own comments as new events.

A tracker write reads the old state, saves its intent, sends the write and checks the result. The next pass makes an interrupted journal entry an event. The recovery duty checks the issue and keeps the uncertain result in the journal.

`undo` restores a field if its current value still matches the result in the journal. To undo a comment, it adds a correction. For an interrupted write, use the journal ID from `status`. For a completed write, use the journal ID from the audit.

## Models and limits

The default scripted model runs offline. Use `--model script:FILE` to replay a fixed sequence of replies. Use `uv sync --extra openai` for an OpenAI-compatible endpoint.

To configure the endpoint, set these variables.

- Set `STEWARD_BASE_URL` to the endpoint URL.
- Set `STEWARD_API_KEY` to the API key.
- Set `STEWARD_MODEL` to the model name.

Set `STEWARD_GATE_MODEL` to use a cheaper model for the gate. Each request carries its duty in `X-Steward-Duty`.

`steward usage` groups calls and reported tokens by duty and model. It includes a cost value when the provider returns one. Calls without usage appear as counts.

The example sets no numeric limits. To add a limit, put its value, kind and source under `[limits.NAME]`. A kind is `system`, `measured` or `ruling`. Unix account IDs are identities. The loader rejects unsourced limits and numbers in other fields.

## Run and rehearse

```bash
uv run steward --root demo status
uv run steward --root demo liveness
uv run steward --root demo usage
uv run steward --root demo search 'reproduction steps'
uv run steward --root demo run --replay example/recording.jsonl
```

A rehearsal uses an isolated snapshot tracker and dry-run writes. It reads recorded time in order. Mark events with `expected_change` in the recording to measure missed changes. The model does not see that field.

The example recording produced this output.

```json
{
  "folder": "demo/rehearsals/20260101T000000",
  "events": 17,
  "settled": 19,
  "pending": 0,
  "gate_calls": 14,
  "duty_runs": 18,
  "writes_by_kind": {
    "comment": 3,
    "labels": 9,
    "question": 1,
    "report": 3
  },
  "tool_calls_by_name": {
    "ask_operator": 1,
    "comment": 3,
    "note": 6,
    "report_to_owner": 3,
    "set_labels": 9,
    "settle": 18,
    "wait": 2
  },
  "gate_events_with_expected_change": 13,
  "missed_changes": [],
  "failures": []
}
```

The extra settlements came from the due list. The gate missed none of the 13 annotated changes.

Use `run --dry-run` to read the local tracker and journal proposed writes in a separate state folder. A normal pass can update the local tracker.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | The operation succeeded. |
| 1 | A pass, rehearsal or liveness check recorded a failure. |
| 2 | The command line syntax was invalid. |
| 3 | The operation was refused or the check could not run. |
| 10 | The signature check found invalid rows. |

The liveness check reads the pass stamp and calls no model. An operator can set a sourced limit for the age of a pass or of a pending event.
Use `liveness_pass_age_seconds` or `liveness_pending_age_seconds`.

## Upgrade from 0.4

Use the new preamble, duty files and routing table. Keep the state folder to preserve the inbox, questions, journal and audit. Existing saved questions use the `new-issue` duty unless they already carry a duty label. The runner does not read old reminder or summary files. Review any open reminders and record live dependencies as waits.

The local example uses its issue tracker and local state. It records reports in the signed log.

If you use an existing workspace, disable any live tracker in its configuration before starting this version. Set the operator account explicitly in `[identity]` if the workspace needs operator commands. A fresh workspace from `steward init` includes the local operator account.
