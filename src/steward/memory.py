"""Verbatim history, binary summaries and saved prompt views."""

import json
from collections import deque
from collections.abc import Callable, Collection, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from .storage import append_row, read_rows, save_json

LINE_BYTES = 512  # Production node target.
REFUSAL_CAP = 24  # Production ruler trial accepted 76% of lines before fallback.
CHAT_MARKS = (64_000, 128_000)  # Published chat view marks.
COMPACTION_MARKS = (16_000, 32_000)  # Production compactor view marks.


@dataclass(frozen=True)
class Message:
    id: int
    kind: str
    text: str
    date: str
    source: str | None = None


@dataclass(frozen=True)
class Span:
    start: int
    count: int

    @property
    def end(self) -> int:
        return self.start + self.count

    @property
    def label(self) -> str:
        return f"{self.start}+{self.count}"

    def children(self) -> tuple["Span", "Span"]:
        half = self.count // 2
        return Span(self.start, half), Span(self.start + half, half)


def byte_size(text: str) -> int:
    return len(text.encode())


def one_line(text: str) -> str:
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def span_line(span: Span, nodes: dict[Span, str]) -> str:
    return f"{span.label}|{one_line(nodes.get(span, '(pending summary)'))}"


def most_due(lines: Sequence[Span], total: int, built: Collection[Span]) -> tuple[int, Span] | None:
    best = None
    best_age, best_width = 0, 1
    for index, (left, right) in enumerate(zip(lines, lines[1:])):
        width = left.count * 2
        if left.start % width or right.count != left.count or left.end != right.start:
            continue
        parent = Span(left.start, width)
        if parent not in built:
            continue
        age = total - (right.end - 1)
        if best is None or age * best_width > best_age * left.count:
            best = index, parent
            best_age, best_width = age, left.count
    return best


class View:
    def __init__(self, marks: tuple[int, int], lines: Sequence[Span] = (), shrinking: bool = False):
        self.low, self.high = marks
        if not 0 < self.low < self.high:
            raise ValueError("View marks must satisfy 0 < low < high")
        self.lines = list(lines)
        self.shrinking = shrinking

    def append(self, message_id: int) -> None:
        self.lines.append(Span(message_id, 1))

    def covered(self) -> int:
        end = 0
        for span in self.lines:
            if (span.start != end or span.count <= 0 or
                    span.count & (span.count - 1) or span.start % span.count):
                raise ValueError("Saved view has invalid coverage")
            end = span.end
        return end

    def settle(self, total: int, nodes: dict[Span, str]) -> bool:
        def size(span: Span) -> int:
            return byte_size(span_line(span, nodes)) + 1

        used = sum(map(size, self.lines))
        self.shrinking = self.shrinking or used > self.high
        merged = False
        while self.shrinking and used > self.low:
            candidate = most_due(self.lines, total, nodes)
            if candidate is None:
                break
            index, parent = candidate
            used += size(parent) - sum(map(size, self.lines[index:index + 2]))
            self.lines[index:index + 2] = [parent]
            merged = True
        if used <= self.low:
            self.shrinking = False
        return merged


@dataclass(frozen=True)
class Verdict:
    accepted: bool
    finished: bool
    feedback: str


class Ruler:
    def __init__(self, limit: int = LINE_BYTES, cap: int = REFUSAL_CAP):
        if min(limit, cap) < 1:
            raise ValueError("Ruler limits must be positive")
        self.limit = limit
        self.cap = cap
        self.refusals = 0
        self.shortest: str | None = None
        self.result: str | None = None

    def submit(self, line: str) -> Verdict:
        if self.result is not None:
            raise RuntimeError("Submission is already complete")
        line = one_line(line)
        data = line.encode()
        size = len(data)
        if size <= self.limit:
            self.result = line
            return Verdict(True, True, f"Accepted at {size} bytes.")
        if self.shortest is None or size < byte_size(self.shortest):
            self.shortest = line
        self.refusals += 1
        finished = self.refusals == self.cap
        if finished:
            self.result = self.shortest
        head = data[:self.limit].decode(errors="ignore")
        next_step = "The shortest submission is kept." if finished else "Please rewrite it shorter."
        return Verdict(False, finished, f"{size} bytes. Fitting head\n{head}\n{next_step}")


@dataclass(frozen=True)
class Compaction:
    span: Span
    sources: tuple[str, ...]
    view: str
    limit: int


Summarize = Callable[[Compaction, Callable[[str], Verdict]], None]


class Memory:
    def __init__(
        self,
        directory: Path,
        summarize: Summarize,
        *,
        line_bytes: int = LINE_BYTES,
        refusal_cap: int = REFUSAL_CAP,
        chat_marks: tuple[int, int] = CHAT_MARKS,
        compaction_marks: tuple[int, int] = COMPACTION_MARKS,
    ):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.log = directory / "messages.jsonl"
        self.tree = directory / "tree.jsonl"
        self.snapshot = directory / "view.json"
        self.summarize = summarize
        self.line_bytes = line_bytes
        self.refusal_cap = refusal_cap
        self.messages = [Message(**row) for row in read_rows(self.log)]
        self.sources = {message.source for message in self.messages if message.source is not None}
        if any(message.id != index for index, message in enumerate(self.messages)):
            raise ValueError("Message IDs are out of order")
        self.nodes: dict[Span, str] = {}
        for row in read_rows(self.tree):
            span = Span(row["start"], row["count"])
            if span in self.nodes:
                raise ValueError(f"Duplicate node {span.label}")
            self.nodes[span] = row["text"]

        if self.snapshot.exists():
            saved = json.loads(self.snapshot.read_text(encoding="utf-8"))
            self.chat_view = self._open_view(chat_marks, saved["chat"])
            self.compaction_view = self._open_view(compaction_marks, saved["compaction"])
            if any(len(saved[name]["lines"]) != len(view.lines) for name, view in (
                ("chat", self.chat_view), ("compaction", self.compaction_view)
            )):
                self._save_views()
        elif self.messages:
            raise ValueError("Restore view.json before reopening existing history")
        else:
            self.chat_view = View(chat_marks)
            self.compaction_view = View(compaction_marks)
            self._save_views()

        self._pending: dict[Span, None] = {}
        self.failures: dict[Span, Exception] = {}
        for index in range(len(self.messages)):
            self._enqueue(Span(index, 1))
        for span in self.nodes:
            self._enqueue_parent(span)

    def _open_view(self, marks: tuple[int, int], saved: dict) -> View:
        view = View(marks, [Span(*pair) for pair in saved["lines"]], saved["shrinking"])
        covered = view.covered()
        if covered > len(self.messages):
            raise ValueError("Saved view extends past the log")
        for index in range(covered, len(self.messages)):
            view.append(index)
        return view

    def _save_views(self) -> None:
        save_json(self.snapshot, {
            name: {
                "lines": [(span.start, span.count) for span in view.lines],
                "shrinking": view.shrinking,
            }
            for name, view in (("chat", self.chat_view), ("compaction", self.compaction_view))
        })

    def _settle(self) -> None:
        total = len(self.messages)
        if self.chat_view.settle(total, self.nodes):
            self.compaction_view.shrinking = True
        self.compaction_view.settle(total, self.nodes)
        self._save_views()

    def append(self, kind: str, text: str, date: str, source: str | None = None) -> Message | None:
        if source is not None and source in self.sources:
            return None
        message = Message(len(self.messages), kind, text, date, source)
        append_row(self.log, asdict(message))
        self.messages.append(message)
        if source is not None:
            self.sources.add(source)
        self.chat_view.append(message.id)
        self.compaction_view.append(message.id)
        self._enqueue(Span(message.id, 1))
        self._settle()
        return message

    def _enqueue(self, span: Span) -> None:
        if span not in self.nodes:
            self._pending[span] = None

    def _enqueue_parent(self, span: Span) -> None:
        width = span.count * 2
        parent = Span(span.start // width * width, width)
        if all(child in self.nodes for child in parent.children()):
            self._enqueue(parent)

    def compact(self) -> None:
        """Drain ready nodes. Try failed nodes again on the next drain."""
        pending = deque(dict.fromkeys((*self.failures, *self._pending)))
        self.failures.clear()
        self._pending.clear()
        while pending:
            span = pending.popleft()
            if span in self.nodes:
                continue
            try:
                text = self._summarize(span)
            except Exception as error:
                self.failures[span] = error
                continue
            append_row(self.tree, {"start": span.start, "count": span.count, "text": text})
            self.nodes[span] = text
            self._enqueue_parent(span)
            pending.extend(self._pending)
            self._pending.clear()
            self._settle()

    def _summarize(self, span: Span) -> str:
        if span.count == 1:
            message = self.messages[span.start]
            sources = (f"{message.kind}: {message.text}",)
        else:
            sources = tuple(self.nodes[child] for child in span.children())
        verbatim = one_line("\n".join(sources))
        if byte_size(verbatim) <= self.line_bytes:
            return verbatim
        context = []
        for line in self.compaction_view.lines:
            if line.start >= span.end or line not in self.nodes:
                break
            context.append(line)
        ruler = Ruler(self.line_bytes, self.refusal_cap)
        # The production compactor's backlog context cap is twice its high mark.
        view = self._render(context, 2 * self.compaction_view.high)
        self.summarize(Compaction(span, sources, view, self.line_bytes), ruler.submit)
        if ruler.result is None:
            raise ValueError("The compaction model did not complete a submission")
        return ruler.result

    def _render(self, spans: Sequence[Span], limit: int) -> str:
        lines = []
        used = 0
        for span in reversed(spans):
            line = span_line(span, self.nodes)
            used += byte_size(line) + 1
            if used > limit:
                break
            lines.append(line)
        omitted = len(spans) - len(lines)
        text = "\n".join(reversed(lines))
        notice = ""
        if omitted:
            notice = f"\nEarlier messages through {spans[omitted - 1].end - 1} are available via zoom."
        return f"<chat>\n{text}\n</chat>{notice}"

    def turn_view(self) -> str:
        # The production chat's backlog cap is three times its high mark.
        return self._render(self.chat_view.lines, 3 * self.chat_view.high)

    def zoom(self, start: int, count: int) -> Message | tuple[str, str]:
        if (count < 1 or count & (count - 1) or start < 0 or
                start % count or start + count > len(self.messages)):
            raise ValueError("Zoom requires an aligned power-of-two span within the log")
        if count == 1:
            return self.messages[start]
        children = Span(start, count).children()
        return span_line(children[0], self.nodes), span_line(children[1], self.nodes)
