# Use the tools from an agent framework

`mpesa_mcp.agent` gives you the MCP server's tools as plain Python tools, with no server process. You get the same validation and the same guardrails: read-only mode, the production lock, the approval threshold, the recipient allowlist and idempotency keys. Configuration comes from the same place as the server (`mpesa init`, or `DARAJA_*` variables).

```bash
pip install "mpesa-daraja-mcp[langchain]"       # or [openai-agents], [agno], [google-adk], [crewai]
```

## Any framework

```python
from mpesa_mcp.agent import INSTRUCTIONS, mpesa_tools

tools = mpesa_tools(toolsets={"stk"})        # or include={"stk_push_and_wait", "get_result"}
for t in tools.values():
    print(t.name, t.parameters)              # name, description, JSON schema

out = await tools["stk_push_and_wait"].call(phone="2547XXXXXXXX", amount=10, account_reference="order-1")
out["status"]                                # SUCCESS, FAILED, UNKNOWN or ACCEPTED
```

Each tool's `call()` returns a dict that can be turned into JSON. Errors come back as `{"error": "..."}` instead of being raised, so the agent can read them. `call_sync()` is the same thing for code that isn't async. Put `INSTRUCTIONS` in the system prompt. It tells the model that `ACCEPTED` doesn't mean paid, and that it must not retry an unknown payout.

## No framework: Anthropic and OpenAI function calling

Pass each tool's `name`, `description` and `parameters` to the model, run the calls it asks for, and send the results back until it stops calling tools. Errors are returned as `{"error": ...}`, so send them back too; the model reads them.

Anthropic Messages API (`pip install anthropic`):

<!-- snippet: anthropic -->
```python
import json

import anthropic
from mpesa_mcp.agent import INSTRUCTIONS, mpesa_tools

tools = mpesa_tools(include={"stk_push_and_wait", "get_result"})
schemas = [{"name": t.name, "description": t.description, "input_schema": t.parameters} for t in tools.values()]
client = anthropic.AsyncAnthropic()


async def run(prompt: str) -> str:
    messages = [{"role": "user", "content": prompt}]
    while True:
        reply = await client.messages.create(model="claude-sonnet-5-5", max_tokens=1024,
                                             system=INSTRUCTIONS, tools=schemas, messages=messages)
        if reply.stop_reason != "tool_use":
            return "".join(b.text for b in reply.content if b.type == "text")
        messages.append({"role": "assistant", "content": reply.content})
        results = [{"type": "tool_result", "tool_use_id": b.id,
                    "content": json.dumps(await tools[b.name].call(**b.input))}
                   for b in reply.content if b.type == "tool_use"]
        messages.append({"role": "user", "content": results})
```

OpenAI Chat Completions API (`pip install openai`):

<!-- snippet: openai -->
```python
import json

import openai
from mpesa_mcp.agent import INSTRUCTIONS, mpesa_tools

tools = mpesa_tools(include={"stk_push_and_wait", "get_result"})
schemas = [{"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
           for t in tools.values()]
client = openai.AsyncOpenAI()


async def run(prompt: str) -> str:
    messages = [{"role": "system", "content": INSTRUCTIONS}, {"role": "user", "content": prompt}]
    while True:
        reply = await client.chat.completions.create(model="gpt-4.1", tools=schemas, messages=messages)
        message = reply.choices[0].message
        if not message.tool_calls:
            return message.content
        messages.append(message)
        for call in message.tool_calls:
            out = await tools[call.function.name].call(**json.loads(call.function.arguments))
            messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(out)})
```

Node, with [`mpesa-daraja`](../node/packages/mpesa-daraja) and `@anthropic-ai/sdk`. `mpesaTools(daraja)` gives the same tools with `parameters` and `execute`; for the Vercel AI SDK use `mpesaAiTools` (below).

```ts
import Anthropic from "@anthropic-ai/sdk";
import { Daraja, INSTRUCTIONS, mpesaTools } from "mpesa-daraja";

const tools = mpesaTools(Daraja.fromEnv(process.env), { include: ["stk_push_and_wait", "get_result"] });
const byName = new Map(tools.map((t) => [t.name, t]));
const client = new Anthropic();

async function run(prompt: string): Promise<string> {
  const messages: Anthropic.MessageParam[] = [{ role: "user", content: prompt }];
  while (true) {
    const reply = await client.messages.create({
      model: "claude-sonnet-5-5", max_tokens: 1024, system: INSTRUCTIONS, messages,
      tools: tools.map((t) => ({ name: t.name, description: t.description, input_schema: t.parameters as any })),
    });
    if (reply.stop_reason !== "tool_use") {
      return reply.content.flatMap((b) => (b.type === "text" ? [b.text] : [])).join("");
    }
    messages.push({ role: "assistant", content: reply.content });
    const results: Anthropic.ToolResultBlockParam[] = [];
    for (const b of reply.content) {
      if (b.type !== "tool_use") continue;
      const out = await byName.get(b.name)!.execute(b.input as Record<string, any>);
      results.push({ type: "tool_result", tool_use_id: b.id, content: JSON.stringify(out) });
    }
    messages.push({ role: "user", content: results });
  }
}
```

## LangChain and LangGraph

```python
from mpesa_mcp.integrations.langchain import mpesa_langchain_tools

tools = mpesa_langchain_tools(toolsets={"stk"})
```

## OpenAI Agents SDK

```python
from agents import Agent
from mpesa_mcp.agent import INSTRUCTIONS
from mpesa_mcp.integrations.openai_agents import mpesa_openai_tools

agent = Agent(name="cashier", instructions=INSTRUCTIONS, tools=mpesa_openai_tools(toolsets={"stk"}))
```

## Agno

```python
from agno.agent import Agent
from mpesa_mcp.agent import INSTRUCTIONS
from mpesa_mcp.integrations.agno import mpesa_agno_tools

agent = Agent(instructions=INSTRUCTIONS, tools=mpesa_agno_tools(toolsets={"stk"}))
```

## Google ADK

```python
from google.adk.agents import Agent
from mpesa_mcp.agent import INSTRUCTIONS
from mpesa_mcp.integrations.google_adk import mpesa_adk_tools

agent = Agent(name="cashier", model="gemini-2.5-flash", instruction=INSTRUCTIONS,
              tools=mpesa_adk_tools(toolsets={"stk"}))
```

## CrewAI

```python
from crewai import Agent
from mpesa_mcp.agent import INSTRUCTIONS
from mpesa_mcp.integrations.crewai import mpesa_crewai_tools

agent = Agent(role="Cashier", goal="Collect M-Pesa payments", backstory=INSTRUCTIONS,
              tools=mpesa_crewai_tools(toolsets={"stk"}))
```

CrewAI 1.7 and later require `mcp<2`, and this package needs `mcp>=2.3`, so pip installs CrewAI 1.6.x alongside it. To use a newer CrewAI, run the MCP server separately and connect to it with CrewAI's MCP support.

## Vercel AI SDK (Node)

The Node library [`mpesa-daraja`](../node/packages/mpesa-daraja) has the same tools, by the same names, for TypeScript agents. It has no MCP server and no Python. Payouts take an `approve` callback in the client options.

```ts
import { generateText } from "ai";
import { Daraja } from "mpesa-daraja";
import { mpesaAiTools, INSTRUCTIONS } from "mpesa-daraja/ai";

const daraja = Daraja.fromEnv(process.env, { approve: async (summary) => askAHuman(summary) });
await generateText({ model, system: INSTRUCTIONS, tools: mpesaAiTools(daraja), prompt });
```

`mpesaTools(daraja)` returns the framework-neutral tools (a JSON schema and `execute`) for any other Node framework.

## Approving payouts

With MCP, a payout above `DARAJA_APPROVAL_THRESHOLD` asks for approval in the chat. Outside MCP, you pass `approve`. It receives a one-line summary and returns `True` to send, and it can be async (for example, to post to Slack and wait for a reply). If you don't pass `approve`, payouts above the threshold are refused and nothing is sent. The same applies to a B2C, B2B or tax payout that would go over `DARAJA_DAILY_BUDGET` or `DARAJA_MONTHLY_BUDGET` (whole shillings, per EAT day and month; failed payouts don't count). In the Node library these are `dailyBudget` / `monthlyBudget`.

```python
tools = mpesa_tools(toolsets={"payouts"}, approve=lambda summary: input(f"{summary} [y/N] ") == "y")
```

Options for all three entry points: `toolsets`, `read_only`, `approve` and `include`. Give an agent only the tools its job needs. A sales agent rarely needs `payouts`.
