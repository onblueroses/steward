"""Each model request carries a duty label and usage stays with that label."""

import sys
from types import SimpleNamespace

from steward import Steward
from steward.models import OpenAIModel
from steward.triage import DemoModel


def test_openai_request_and_usage_are_tagged_by_duty(monkeypatch):
    requests = []

    def create(**kwargs):
        requests.append(kwargs)
        message = SimpleNamespace(content="{}", tool_calls=[])
        usage = SimpleNamespace(prompt_tokens=7, completion_tokens=3, total_tokens=10, cost=0.001)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage, model=kwargs["model"])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=lambda **kwargs: client))
    model = OpenAIModel("https://example.com/v1", "test-key", "work-model", "gate-model")
    assert model.complete([], [], duty="gate").usage["cost"] == 0.001
    assert model.complete([], [], duty="follow-up").usage["total_tokens"] == 10
    assert [(r["model"], r["extra_headers"]["X-Steward-Duty"]) for r in requests] == [
        ("gate-model", "gate"), ("work-model", "follow-up"),
    ]


def test_record_reports_gate_and_duty_calls_separately(root):
    s = Steward(root, DemoModel())
    assert s.run(now=1.0).ok and s.run(now=2.0).ok
    counts = {r["duty"]: r["calls"] for r in s.record.usage()}
    assert counts == {"follow-up": 2, "gate": 1, "new-issue": 10, "out-of-post": 2,
                      "review": 1, "worker-question": 2}
