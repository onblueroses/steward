# steward

[![CI](https://github.com/onblueroses/steward/actions/workflows/ci.yml/badge.svg)](https://github.com/onblueroses/steward/actions/workflows/ci.yml)
[![License](https://img.shields.io/github/license/onblueroses/steward)](LICENSE)

A steward keeps one domain in order. It settles routine events in code and asks a model for judgment when a duty needs it. Each duty starts a fresh run.

The example steward works in an issue tracker made of local files. It labels issues, detects duplicates and answers workers on their issues. It reports work outside its duties to the responsible owner. Run the example offline with a scripted model.

## The loop

```text
 tracker events      operator answers      due waits      open writes
       |                    |                  |               |
       +--------------------+------------------+---------------+
                                |
                                v
                   durable inbox + family locks
                                |
                                v
                             router
           +--------------------+------------------------+
           |                    |                        |
     program settles      known duty              one gate call
           |                    |                 /            \
           |                    |           no change     duty / batch /
           |                    |                |         other owner
           |                    +----------------|---------------+
           |                                     |               |
           |                                     |               v
           |                                     |         fresh duty run <-> tool results
           |                                     |          |          |
           |                                     |      wait / note    |
           |                                     |                     v
           |                                     |        write checks + journal
           |                                     |                     |
           +-------------------------------------+---------------------+
                                                 |
                                                 v
                                     signed outcome, then ack
```

A pass processes one snapshot of pending events. A duty starts with its instructions and the facts for the current issue. It can call tools and use their results in the same run. The run succeeds when it settles every offered event without a tool failure. An event that arrives during a family run can enter the next pass.

## Why fresh runs

Fresh runs read decisions and current work from durable records. The due list starts a run when a wait reaches its check time. The offline example shows both mechanisms.

## Mechanisms and lessons

| Mechanism | Where | Lesson |
|---|---|---|
| Durable inbox and signed outcomes | `inbox.py`, `signing.py` | Save the event before acting. Save its signed outcome before acknowledgment. |
| Router and family locks | `router.py`, `steward.py` | Keep related work together. Queue arrivals while a family is active. |
| Gate | `gate.py`, `rehearse.py` | Measure missed changes on a replay. Overall accuracy can hide those misses. |
| Fresh runs | `example/PREAMBLE.md`, `example/duties/` | Give each duty the current facts it needs. |
| Wait ledger and due list | `tables.py` | Record a dependency and a time to check it. |
| Owner index and ticket note | `tables.py` | Keep ownership and current decisions where the next run can read them. |
| Write checks and undo | `tools.py`, `journal.py` | Do not edit an author's text. Check proposed changes and record writes in the journal. |
| Operator questions | `questions.py` | Store a decision with options. Deliver the answer to the duty that asked. |
| Duty labels | `models.py`, `record.py` | Record calls and provider usage by duty. |
| Rehearsal and liveness | `rehearse.py`, `liveness.py` | Check behavior on a recording. Check liveness outside the runner. |

## Try the example

Install Python 3.11 or newer and uv. Run these commands from a source checkout. The demo and tests use no service credentials.

```bash
uv sync
uv run steward demo demo
uv run pytest
```

The demo ran as follows.

```text
$ steward init demo    # init
steward created in demo. Next: steward --root demo run

$ steward --root demo run    # first pass
gate calls: 1, duty runs: 8, events settled: 9
  e-cc70b1d6bd23 [handled] No change.
  e-1d3d033a6620 [handled] Issue 1: labelled bug and asked for steps.
  e-6160eb32dd67 [handled] Issue 2: labelled enhancement.
  e-132a0f6702f2 [handled] Issue 3: reported to the infrastructure owner.
  e-f5d359417464 [handled] Issue 4: asked the operator.
  e-d828aed3e8bb [handled] Issue 5: labelled docs.
  e-b91d67794aa1 [handled] Reviewed the event. No change.
  e-853decccbc5e [handled] Issue 5: answered the worker.
  e-9fcd651822be [handled] Issue 6: duplicate of 5.

$ steward --root demo questions    # questions
q-1 [open] May a reply go out as the operator? options ['keep-internal', 'approve-draft'] (recommended keep-internal)
    Issue 4 asks for a reply in the operator's name.

$ steward --root demo answer q-1 keep-internal    # answer q-1
answer stored. Event e-a263385051bd opens the waiting duty on the next pass.

$ steward --root demo run    # second pass
gate calls: 0, duty runs: 2, events settled: 2
  e-a263385051bd [handled] Issue 4: recorded the operator's decision on q-1.
  e-39fd7faacfee [handled] Issue 1: checked the wait. Reproduction steps are still missing.

$ steward --root demo verify    # verify outcomes
11 signed rows, all valid
1 signed rows, all valid

$ steward --root demo status    # status
pending events: 0
active waits: 0
open questions: 0
journaled writes: 8, outcomes: 11
```

A supervisor can start `steward run` when the tracker delivers events or at the time that `steward next-due` reports. Run `steward liveness` outside that supervisor. See the configuration, dry-run commands and file formats in [Details](docs/details.md).
