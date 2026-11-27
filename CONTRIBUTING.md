# Contributing

Keep the package small enough to read in an afternoon.

## Installation and tests

```sh
uv sync
uv run pytest -q
uv run steward demo /tmp/steward-demo
uv build
```

The test suite and demo run offline with scripted models and local fixtures.

## Rules for a change

- Cover each new mechanism with a test. Include a control for each failure case.
- Keep failed reads and calls visible to the caller.
- Append to the history and tree logs. Correct a message with a new message.
- Keep the runtime on the standard library.
- Use short, active sentences for model instructions and tool feedback.
- Use a short, capitalized imperative commit subject.
