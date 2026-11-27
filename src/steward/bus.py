"""A bridge for addressed local messages and an in-memory bus adapter."""

import asyncio
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from .chat import Chat, Incoming


@dataclass(frozen=True)
class Envelope:
    id: int
    sender: str
    recipient: str
    text: str
    intent: str
    namespace: str = ""

    def incoming(self) -> Incoming:
        header = f"[bus @{self.sender} #{self.id} {self.intent}]"
        return Incoming(f"{header} {self.text}", "work", f"bus:{self.namespace}:{self.id}")


class Bus(Protocol):
    def send(self, sender: str, recipient: str, text: str, intent: str) -> bool: ...
    async def listen(self, recipient: str) -> tuple[Envelope, ...]: ...
    def acknowledge(self, recipient: str, batch: tuple[Envelope, ...]) -> None: ...


class LocalBus:
    """Keep each batch queued until the bridge acknowledges it."""

    def __init__(self, *recipients: str):
        self._queues: dict[str, list[Envelope]] = {name: [] for name in recipients}
        self._next = 1
        self._namespace = uuid4().hex

    def send(self, sender: str, recipient: str, text: str, intent: str = "inform") -> bool:
        if recipient not in self._queues:
            return False
        self._queues[recipient].append(Envelope(self._next, sender, recipient, text, intent, self._namespace))
        self._next += 1
        return True

    async def listen(self, recipient: str) -> tuple[Envelope, ...]:
        return tuple(self._queues[recipient])

    def acknowledge(self, recipient: str, batch: tuple[Envelope, ...]) -> None:
        queue = self._queues[recipient]
        if tuple(queue[:len(batch)]) != batch:
            raise ValueError("Bus acknowledgment does not match the pending batch")
        del queue[:len(batch)]


class Bridge:
    def __init__(self, chat: Chat, bus: Bus):
        self.chat = chat
        self.bus = bus
        self._listen_lock = asyncio.Lock()

    async def poll(self) -> int:
        # Listening can announce idle to senders. Keep the lock through the reply.
        async with self._listen_lock:
            await self.chat.wait_idle()
            batch = await self.bus.listen(self.chat.name)
            if batch:
                await self.chat.receive(*(message.incoming() for message in batch))
                self.bus.acknowledge(self.chat.name, batch)
            return len(batch)
