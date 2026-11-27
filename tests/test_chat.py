import asyncio

from steward.bus import Bridge, LocalBus
from steward.chat import Action, ApprovalRequired, Chat, Effect, Incoming, Outcome
from steward.memory import Memory


def make_chat(directory, name, model_factory, **options):
    return Chat(
        name, Memory(directory, lambda task, submit: submit("summary")),
        rules=options.pop("rules", lambda: "Listen to the operator."),
        model_factory=model_factory, **options,
    )


def test_stable_prompt_state_and_idle_reload(tmp_path):
    async def scenario():
        calls, starts = [], []
        state = {"rules": "Original rule", "wake": "First wake", "date": "day one", "device": "desk"}

        def factory():
            starts.append(len(starts))

            async def run(turn, tools):
                calls.append(turn)
                return "Understood."

            return run

        chat = make_chat(
            tmp_path, "ops", factory, rules=lambda: state["rules"], wake=lambda: state["wake"],
            clock=lambda: state["date"], device=lambda: state["device"],
        )
        await chat.receive(Incoming("first"))
        first = chat.runtime
        state.update(wake="Later wake", date="day two", device="field")
        assert not chat.refresh()
        await chat.receive(Incoming("second"))
        assert chat.runtime is first
        assert calls[0].system == calls[1].system
        assert "Later wake" not in calls[1].system
        assert "</chat>\n\ndate: day two\ndevice: field\n\nuser: second" in calls[1].input
        assert "second" not in calls[1].view
        before = chat.memory.log.read_bytes()
        state["rules"] = "Revised rule"
        assert chat.refresh()
        assert chat.runtime.rules_hash != first.rules_hash
        assert "Revised rule" in chat.runtime.system and "Later wake" in chat.runtime.system
        assert len(starts) == 2
        assert chat.memory.log.read_bytes() == before

    asyncio.run(scenario())


def test_busy_chat_waits_before_reloading_rules(tmp_path):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        rules = ["first"]

        async def run(turn, tools):
            entered.set()
            await release.wait()
            return turn.system

        chat = make_chat(tmp_path, "ops", lambda: run, rules=lambda: rules[0])
        first = chat.runtime
        restarts = []
        active = asyncio.create_task(chat.receive(Incoming("start")))
        await entered.wait()
        rules[0] = "second"
        assert chat.busy and not chat.refresh()
        assert not chat.refresh(lambda: restarts.append("restart"))
        assert restarts == []
        assert chat.runtime is first
        release.set()
        assert await active == first.system
        assert chat.refresh(lambda: restarts.append("restart"))
        assert restarts == ["restart"]
        assert chat.runtime is first
        assert not chat.busy and chat.refresh()

    asyncio.run(scenario())


def test_bridge_holds_listen_until_entire_batch_and_reply_end(tmp_path):
    async def scenario():
        timeline = []
        entered, release, polling = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class ObservedBus(LocalBus):
            async def listen(self, recipient):
                timeline.append(("listen", recipient))
                return await super().listen(recipient)

            def acknowledge(self, recipient, batch):
                timeline.append(("ack", recipient))
                super().acknowledge(recipient, batch)

        bus = ObservedBus("ops", "partner")

        async def run(turn, tools):
            timeline.append(("start", "ops"))
            assert [message.text for message in turn.messages] == [
                "[bus @partner #1 request] one", "[bus @partner #2 inform] two",
            ]
            assert [row.text for row in chat.memory.messages] == [m.text for m in turn.messages]
            entered.set()
            await release.wait()
            assert tools.send("partner", "received both", "reply")
            timeline.append(("end", "ops"))
            return "Answered."

        chat = make_chat(tmp_path, "ops", lambda: run, send=bus.send)
        bridge = Bridge(chat, bus)
        assert not bus.send("partner", "unknown", "no route")
        assert bus.send("partner", "ops", "one", "request")
        assert bus.send("partner", "ops", "two", "inform")
        first = asyncio.create_task(bridge.poll())
        await entered.wait()

        async def poll_again():
            polling.set()
            return await bridge.poll()

        second = asyncio.create_task(poll_again())
        await polling.wait()
        assert timeline == [("listen", "ops"), ("start", "ops")]
        assert not second.done() and chat.busy
        release.set()
        assert await first == 2
        assert await second == 0
        assert timeline == [
            ("listen", "ops"), ("start", "ops"), ("end", "ops"), ("ack", "ops"), ("listen", "ops"),
        ]
        reply, = await bus.listen("partner")
        assert reply.sender == "ops" and reply.text == "received both"

    asyncio.run(scenario())


def test_authority_asks_for_only_the_three_protected_effects(tmp_path):
    async def scenario():
        performed = []
        approved = []

        def run_action(arguments):
            performed.append(arguments["item"])
            return Outcome(f"Changed {arguments['item']}.", "Restore the old value.")

        actions = {effect.name: Action(effect, run_action) for effect in Effect}

        async def run(turn, tools):
            item = turn.messages[0].text
            for effect in Effect:
                result = tools.act(effect.name, item=item)
                if effect is Effect.ROUTINE or (effect is Effect.SPEND and item == "authorized"):
                    assert isinstance(result, Outcome)
                else:
                    assert isinstance(result, ApprovalRequired)
            return "Routine action complete. Restore the old value to undo it."

        def approval(request):
            approved.append((request.effect, request.arguments["item"]))
            return request.effect is Effect.SPEND and request.arguments["item"] == "authorized"

        chat = make_chat(tmp_path, "ops", lambda: run, actions=actions, approved=approval)
        await chat.receive(Incoming("ordinary"))
        assert performed == ["ordinary"]
        assert [effect for effect, _ in approved] == list(Effect)[1:]
        await chat.receive(Incoming("authorized"))
        assert performed == ["ordinary", "authorized", "authorized"]
        results = [row.text for row in chat.memory.messages if row.kind == "result"]
        assert "Done. Changed ordinary.\nUndo. Restore the old value." in results
        assert sum(text.startswith("Ask the operator") for text in results) == 5

    asyncio.run(scenario())
