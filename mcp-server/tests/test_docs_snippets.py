"""The no-framework snippets in docs/agent-frameworks.md, run against the simulator with fake LLM clients."""

import json
import re
import sys
import types
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from test_simulator import live  # noqa: F401  (fixture)

from mpesa_mcp.agent import INSTRUCTIONS

DOC = Path(__file__).resolve().parents[2] / "docs" / "agent-frameworks.md"
ARGS = {"phone": "254712345678", "amount": 10, "account_reference": "doc-test"}


def snippet(name: str) -> str:
    m = re.search(rf"<!-- snippet: {name} -->\n```python\n(.*?)```", DOC.read_text(), re.S)
    assert m, f"snippet {name!r} missing from {DOC.name}"
    return m.group(1)


class Scripted:
    """Returns the scripted replies in turn and keeps a copy of each request."""

    def __init__(self, replies):
        self.replies, self.requests = list(replies), []

    async def create(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.replies.pop(0)


def run_snippet(name, module, monkeypatch):
    monkeypatch.setitem(sys.modules, name, module)
    ns: dict = {}
    exec(compile(snippet(name), f"{DOC.name}:{name}", "exec"), ns)
    return ns["run"]


async def test_anthropic_snippet(live, monkeypatch):  # noqa: F811
    api = Scripted([
        NS(stop_reason="tool_use", content=[NS(type="tool_use", id="tu1", name="stk_push_and_wait", input=ARGS)]),
        NS(stop_reason="end_turn", content=[NS(type="text", text="Paid.")]),
    ])
    module = types.ModuleType("anthropic")
    module.AsyncAnthropic = lambda: NS(messages=api)
    run = run_snippet("anthropic", module, monkeypatch)

    assert await run("Charge 10 shillings") == "Paid."
    first, second = api.requests
    assert first["system"] == INSTRUCTIONS
    assert {t["name"] for t in first["tools"]} == {"stk_push_and_wait", "get_result"}
    assert all(t["input_schema"]["type"] == "object" for t in first["tools"])
    [result] = second["messages"][-1]["content"]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "tu1"
    assert json.loads(result["content"])["status"] == "SUCCESS"


async def test_openai_snippet(live, monkeypatch):  # noqa: F811
    call = NS(id="c1", function=NS(name="stk_push_and_wait", arguments=json.dumps(ARGS)))
    api = Scripted([
        NS(choices=[NS(message=NS(tool_calls=[call], content=None))]),
        NS(choices=[NS(message=NS(tool_calls=None, content="Paid."))]),
    ])
    module = types.ModuleType("openai")
    module.AsyncOpenAI = lambda: NS(chat=NS(completions=api))
    run = run_snippet("openai", module, monkeypatch)

    assert await run("Charge 10 shillings") == "Paid."
    first, second = api.requests
    assert first["messages"][0] == {"role": "system", "content": INSTRUCTIONS}
    assert {t["function"]["name"] for t in first["tools"]} == {"stk_push_and_wait", "get_result"}
    tool_msg = second["messages"][-1]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "c1"
    assert json.loads(tool_msg["content"])["status"] == "SUCCESS"


def test_missing_marker_fails():
    with pytest.raises(AssertionError):
        snippet("nope")
