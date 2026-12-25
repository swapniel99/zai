"""
travel_agent.py — ZAI (Zen Adventure Intelligence) core loop.

Connects to mcp_server.py via stdio, runs a native tool-calling loop
using llm_gatewayV2, and returns a Markdown itinerary string.

SSE event schema (run_stream):
  {"type": "tool_start", "tool": "<name>", "label": "<human label>"}
  {"type": "tool_end",   "tool": "<name>", "label": "<human label>"}
  {"type": "response",   "text": "<markdown>", "history": [...]}
  {"type": "error",      "message": "<msg>"}
  {"type": "done"}
"""

import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Literal

_LOG_DIR = Path(__file__).parent / "logs"
_log = logging.getLogger("zai.agent")

from dotenv import load_dotenv

load_dotenv()

from pydantic import BaseModel, Field

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from client import LLM

_PROMPT_PATH = Path(__file__).parent / "prompt.md"
_MCP_SERVER = Path(__file__).parent / "mcp_server.py"
MAX_TURNS = 20
LLM_PROVIDER: str | None = os.getenv("LLM_PROVIDER")  # e.g. "cerebras", "groq", None = auto
MCP_PORT: int = int(os.getenv("MCP_PORT", "8000"))
MCP_SERVER_URL: str = os.getenv("MCP_SERVER_URL", f"http://127.0.0.1:{MCP_PORT}/mcp")
MCP_AUTH_TOKEN: str | None = os.getenv("MCP_AUTH_TOKEN") or None  # must match mcp_server.py

def _tool_label(name: str, args: dict) -> str:
    q = args.get("query", "")
    match name:
        case "search_web_tool":
            return f"Searching the web for '{q}'"
        case "search_reddit_tool":
            return f"Searching Reddit for '{q}'"
        case "search_media_tool":
            kind = args.get("media_type", "image")
            return f"Finding {kind}s for '{q}'"
        case "read_webpage_tool":
            url = args.get("url", "")
            host = url.split("/")[2] if url.count("/") >= 2 else url
            return f"Reading {host}"
        case "calendar_math_tool":
            return f"Resolving date '{q}'"
        case "get_climate_data_tool":
            loc = args.get("location", "")
            when = args.get("month", "")
            if args.get("start_date"):
                when = f"{args['start_date']} to {args.get('end_date', '')}"
            return f"Fetching climate for {loc}, {when}"
        case _:
            return name


# ── Pydantic schemas ──────────────────────────────────────────────────────────

class ToolDef(BaseModel):
    name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)


class TraceEvent(BaseModel):
    kind: Literal["llm_call", "tool_call", "verdict"]
    turn: int
    provider: str | None = None
    model: str | None = None
    latency_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read: int | None = None
    cache_create: int | None = None
    tool_name: str | None = None
    tool_args: dict | None = None
    tool_result: str | None = None
    text: str | None = None
    reasoning_text: str | None = None
    verdict_data: dict | None = None


class TravelVerdict(BaseModel):
    passed: bool
    issues: list[str]
    refined_response: str | None = None


class AgentTrace(BaseModel):
    goal: str
    events: list[TraceEvent] = Field(default_factory=list)
    started_at: float = Field(default_factory=time.time)

    def add(self, **kw) -> None:
        self.events.append(TraceEvent(**kw))

    def summary(self) -> dict:
        llm_calls = [e for e in self.events if e.kind == "llm_call"]
        tool_calls = [e for e in self.events if e.kind == "tool_call"]
        return {
            "llm_turns": len(llm_calls),
            "tool_calls": len(tool_calls),
            "total_in_tokens": sum(e.input_tokens or 0 for e in llm_calls),
            "total_out_tokens": sum(e.output_tokens or 0 for e in llm_calls),
            "cache_reads": sum(e.cache_read or 0 for e in llm_calls),
            "wall_clock_s": round(time.time() - self.started_at, 2),
        }


# ── Helpers ───────────────────────────────────────────────────────────────────

import re as _re

_STEP_BLOCK_RE = _re.compile(
    r"```[\s\S]*?\[Step 0.*?```|"          # fenced block starting with [Step 0
    r"\[Step \d+:.*?\][\s\S]*?(?=\n\n|\Z)",  # bare [Step N:...] paragraphs
    _re.DOTALL,
)

def _strip_reasoning(text: str) -> str:
    return _STEP_BLOCK_RE.sub("", text).strip()


def _mcp_tool_to_v2(t) -> dict:
    return ToolDef(
        name=t.name,
        description=t.description or "",
        input_schema=t.inputSchema or {"type": "object", "properties": {}},
    ).model_dump()


def _load_system_prompt() -> str:
    base = _PROMPT_PATH.read_text()
    now = datetime.now()
    date_line = (
        f"\n\n---\n**Current date and time:** "
        f"{now.strftime('%A, %B %d, %Y at %H:%M')}. "
        f"Use this as your temporal anchor for all date reasoning. "
        f"\n\n**IMPORTANT:** Your final response (when you have no more tool calls) must contain "
        f"ONLY the Markdown itinerary defined in Section 4. "
        f"No reasoning block, no preamble, no explanation of what you searched."
    )
    return base + date_line


async def _dispatch_tool_calls(
    session: ClientSession,
    tool_calls: list[dict],
    queue: asyncio.Queue | None = None,
) -> list[dict]:
    async def _run_one(tc: dict) -> dict:
        label = _tool_label(tc["name"], tc.get("arguments") or {})
        if queue:
            await queue.put({"type": "tool_start", "tool": tc["name"], "label": label})
        result = await session.call_tool(tc["name"], tc.get("arguments") or {})
        text = result.content[0].text if result.content else ""
        _log.info("tool %-22s → %d chars", tc["name"], len(text))
        if queue:
            await queue.put({"type": "tool_end", "tool": tc["name"], "label": label})
        return {
            "role": "tool",
            "tool_call_id": tc["id"],
            "tool_name": tc["name"],
            "content": text,
        }

    async with asyncio.TaskGroup() as tg:
        tasks = [tg.create_task(_run_one(tc)) for tc in tool_calls]
    return [t.result() for t in tasks]


# ── Agent loop ────────────────────────────────────────────────────────────────

async def _run_native_loop(
    session: ClientSession,
    tools: list[dict],
    messages: list[dict],
    system: str,
    trace: AgentTrace,
    queue: asyncio.Queue | None = None,
) -> str:
    llm = LLM()

    for turn in range(1, MAX_TURNS + 1):
        if queue:
            label = "Crafting your itinerary..." if turn > 1 else "Thinking..."
            await queue.put({"type": "thinking", "label": label})
        reply = llm.chat(
            messages=messages,
            system=system,
            cache_system=True,
            tools=tools,
            tool_choice="auto",
            temperature=0.3,
            max_tokens=8192,
            provider=LLM_PROVIDER,
            reasoning="off",
        )

        _log.info(
            "turn=%d provider=%s model=%s latency=%dms "
            "in=%d out=%d cache_read=%d cache_create=%d tools=%d",
            turn,
            reply.get("provider", "?"),
            reply.get("model", "?"),
            reply.get("latency_ms", 0),
            reply.get("input_tokens", 0),
            reply.get("output_tokens", 0),
            reply.get("cache_read_input_tokens", 0),
            reply.get("cache_creation_input_tokens", 0),
            len(reply.get("tool_calls") or []),
        )
        trace.add(
            kind="llm_call",
            turn=turn,
            provider=reply.get("provider"),
            model=reply.get("model"),
            latency_ms=reply.get("latency_ms"),
            input_tokens=reply.get("input_tokens"),
            output_tokens=reply.get("output_tokens"),
            cache_read=reply.get("cache_read_input_tokens"),
            cache_create=reply.get("cache_creation_input_tokens"),
            text=reply.get("text"),
            reasoning_text=reply.get("reasoning_text"),
        )

        if reply.get("reasoning_text") and queue:
            await queue.put({"type": "reasoning", "text": reply["reasoning_text"]})

        tool_calls = reply.get("tool_calls") or []
        if not tool_calls:
            return _strip_reasoning(reply.get("text", ""))

        messages.append({
            "role": "assistant",
            "content": reply.get("text", "") or "",
            "tool_calls": tool_calls,
        })

        results = await _dispatch_tool_calls(session, tool_calls, queue)
        for tc, r in zip(tool_calls, results):
            trace.add(
                kind="tool_call",
                turn=turn,
                tool_name=tc["name"],
                tool_args=tc.get("arguments"),
                tool_result=r["content"],
            )
        messages.extend(results)

    raise RuntimeError(f"agent exceeded MAX_TURNS={MAX_TURNS}")


# ── Verifier ──────────────────────────────────────────────────────────────────

def _verify_itinerary(trace: AgentTrace, user_message: str, response: str, history: list[dict] | None = None) -> TravelVerdict:
    tool_names = [e.tool_name for e in trace.events if e.kind == "tool_call"]
    schema = TravelVerdict.model_json_schema()
    prior = ""
    if history:
        last = [m for m in history[-6:] if m.get("role") in ("user", "assistant")]
        if last:
            prior = "Recent conversation history (for context):\n" + "\n".join(
                f"{m['role'].upper()}: {str(m.get('content',''))[:400]}" for m in last
            ) + "\n\n"
    llm = LLM()
    reply = llm.chat(
        prompt=(
            f"You are a travel itinerary verifier.\n\n"
            f"{prior}"
            f"Latest user message:\n{user_message}\n\n"
            f"The agent called these tools: {tool_names}\n\n"
            f"The agent's final response:\n{response}\n\n"
            "First determine the response type:\n"
            "- CLARIFICATION: agent is asking the user for missing info (departure city, number of days, budget tier, etc.)\n"
            "- OPTIONS: agent is presenting 2-3 destination choices (e.g. '## Top Picks for [Timeframe]') and waiting for user to pick one before building a full itinerary\n"
            "- ITINERARY: agent produced a full structured travel plan with a '# Solo Travel Plan:' heading\n\n"
            "If CLARIFICATION or OPTIONS: set passed=true, issues=[], refined_response=null. Do not check further.\n\n"
            "If ITINERARY, check ONLY these 5 criteria — do not invent others:\n"
            "1. Response is Markdown (no raw [Step N:] reasoning blocks, no JSON).\n"
            "2. Response addresses the user's actual destination/timeframe/request.\n"
            "3. Response has day-by-day or structured itinerary content (not just generic advice).\n"
            "4. Response does not offer to make bookings or payments.\n"
            "5. If dates were mentioned by user, response includes specific dates or date ranges.\n"
            "Do NOT flag: heading wording, tone, style, group size labels, meta-questions, or anything not in the 5 criteria above.\n"
            "If passed=false, write a corrected refined_response fixing only the failed checks. "
            "If passed=true, set refined_response=null."
        ),
        system="Return a single TravelVerdict object. Be strict but fair.",
        cache_system=True,
        response_format={
            "type": "json_schema",
            "schema": schema,
            "name": "TravelVerdict",
            "strict": True,
        },
        reasoning="medium",
        temperature=0,
        max_tokens=8192,
        provider=LLM_PROVIDER,
    )

    if reply.get("parsed"):
        verdict = TravelVerdict.model_validate(reply["parsed"])
        if verdict.passed:
            _log.info("verifier passed")
        else:
            _log.warning("verifier failed issues=%s refined=%s", verdict.issues, bool(verdict.refined_response))
        return verdict
    # Structured output not honoured — assume passed to avoid blocking the user.
    _log.warning("verifier structured output not honoured; assuming passed")
    return TravelVerdict(passed=True, issues=[], refined_response=None)


# ── Core runner (shared by both entrypoints) ──────────────────────────────────

async def _run_core(
    user_message: str,
    history: list[dict],
    queue: asyncio.Queue | None = None,
) -> tuple[str, list[dict]]:
    system = _load_system_prompt()
    messages = history + [{"role": "user", "content": user_message}]

    _log.info("run_core query=%r", user_message[:120])
    headers = {"Authorization": f"Bearer {MCP_AUTH_TOKEN}"} if MCP_AUTH_TOKEN else None
    async with (
        create_mcp_http_client(headers=headers) as http_client,
        streamable_http_client(MCP_SERVER_URL, http_client=http_client) as (read, write, _),
    ):
        async with ClientSession(read, write) as session:
            await session.initialize()
            mcp_tools = (await session.list_tools()).tools
            tools = [_mcp_tool_to_v2(t) for t in mcp_tools]
            _log.info("mcp connected tools=%s", [t.name for t in mcp_tools])
            trace = AgentTrace(goal=user_message)
            response = await _run_native_loop(session, tools, messages, system, trace, queue)

    if queue:
        await queue.put({"type": "thinking", "label": "Verifying itinerary..."})
    verdict = _verify_itinerary(trace, user_message, response, history)
    trace.add(
        kind="verdict",
        turn=0,
        verdict_data=verdict.model_dump(exclude={"refined_response"}),
    )
    if queue:
        await queue.put({
            "type": "verifier",
            "passed": verdict.passed,
            "issues": verdict.issues,
        })
    if not verdict.passed and verdict.refined_response:
        response = verdict.refined_response

    summary = trace.summary()
    _log.info(
        "done turns=%d tool_calls=%d in=%d out=%d cache_reads=%d wall=%.1fs response_chars=%d",
        summary["llm_turns"], summary["tool_calls"],
        summary["total_in_tokens"], summary["total_out_tokens"],
        summary["cache_reads"], summary["wall_clock_s"], len(response),
    )
    messages.append({"role": "assistant", "content": response})
    _write_trace(trace)
    return response, messages


def _write_trace(trace: AgentTrace) -> None:
    _LOG_DIR.mkdir(exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = _LOG_DIR / f"trace_{ts}.json"
    path.write_text(json.dumps(trace.model_dump(), indent=2, default=str))


# ── Public: blocking ──────────────────────────────────────────────────────────

async def run(user_message: str, history: list[dict]) -> tuple[str, list[dict]]:
    """Single-turn agent call. Returns (markdown, updated_history)."""
    return await _run_core(user_message, history)


# ── Public: SSE streaming ─────────────────────────────────────────────────────

async def run_stream(user_message: str, history: list[dict]) -> AsyncIterator[dict]:
    """
    Async generator yielding SSE event dicts.
    Yields tool_start/tool_end during search, then response + done.
    """
    queue: asyncio.Queue[dict | None] = asyncio.Queue()

    async def _agent_task():
        try:
            response, updated_history = await _run_core(user_message, history, queue)
            await queue.put({"type": "response", "text": response, "history": updated_history})
        except Exception as exc:
            # Unwrap ExceptionGroup to surface the real cause
            root = exc
            while hasattr(root, "exceptions") and root.exceptions:
                root = root.exceptions[0]
            await queue.put({"type": "error", "message": f"{type(root).__name__}: {root}"})
        finally:
            await queue.put(None)  # sentinel

    task = asyncio.create_task(_agent_task())

    try:
        while True:
            event = await queue.get()
            if event is None:
                break
            yield event
        yield {"type": "done"}
    finally:
        task.cancel()


# ── CLI for quick testing ─────────────────────────────────────────────────────

async def _cli() -> None:
    print(f"Connecting to MCP server at {MCP_SERVER_URL}")
    print("ZAI (Zen Adventure Intelligence) — type 'quit' to exit\n")
    history: list[dict] = []
    while True:
        user_input = input("You: ").strip()
        if user_input.lower() in ("quit", "exit"):
            break
        if not user_input:
            continue
        print()
        async for event in run_stream(user_input, history):
            if event["type"] == "thinking":
                print(f"  💭 {event['label']}")
            elif event["type"] == "reasoning":
                print(f"\n  🧠 Reasoning:\n{event['text']}\n")
            elif event["type"] == "tool_start":
                print(f"  ⚙  {event['label']}...")
            elif event["type"] == "response":
                history = event["history"]
                print(f"\n{event['text']}\n")
            elif event["type"] == "error":
                print(f"  ✗  Error: {event['message']}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(_cli())
