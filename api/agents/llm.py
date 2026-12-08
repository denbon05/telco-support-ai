"""The single boundary every LLM run passes: agents are built and run here."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Literal, cast

import httpx2
from agents import (
    Agent,
    AgentOutputSchema,
    RunConfig,
    Runner,
    Tool,
    ToolCallItem,
    ToolCallOutputItem,
    ToolsToFinalOutputFunction,
    TResponseInputItem,
    set_default_openai_api,
    set_default_openai_client,
    set_tracing_disabled,
)
from agents.result import RunResult
from openai import AsyncOpenAI
from pydantic import BaseModel

from api.adapters import llm_pool
from api.repositories import telemetry
from core import config
from core.logging import get_logger, read_trace_id, shorten_for_log

logger = get_logger(__name__)

# The data agent calling its four tools one by one, a final report and one
# retry after a bad call.
MAX_AGENT_TURNS = 6

# Gemma, served without a reasoning parser, writes its reasoning into the
# answer between these markers. Reasoning is no report: it would reach the
# editor as if it were facts, and from the editor's own run, the subscriber.
# A block the model never closed runs to the end of the text.
THOUGHT_BLOCK = re.compile(r"<\|channel>.*?(?:<channel\|>|\Z)", re.DOTALL)

# The model setup_model() connected; agents are built on it.
MODEL_NAME = ""


def setup_model() -> str:
    """Connect the LLM: set the SDK's default client and model; return the model."""
    global MODEL_NAME
    if not config.LLM_BASE_URL or not config.LLM_MODEL:
        raise SystemExit(
            "No config.LLM_BASE_URL/config.LLM_MODEL: copy .env.example to .env and fill it in"
        )

    client = AsyncOpenAI(
        base_url=config.LLM_BASE_URL,
        api_key=config.LLM_API_KEY,
        # Retries network errors, 408, 409, 429 and 5xx with jittered backoff.
        max_retries=2,
        http_client=httpx2.AsyncClient(
            trust_env=False, timeout=config.LLM_TIMEOUT_SEC
        ),
    )
    set_default_openai_client(client, use_for_tracing=False)
    set_default_openai_api("chat_completions")
    set_tracing_disabled(True)
    MODEL_NAME = config.LLM_MODEL
    return config.LLM_MODEL


@dataclass(frozen=True)
class ToolCall:
    name: str
    output: str


@dataclass(frozen=True)
class AgentRun:
    """The outcome of one agent run."""

    output: Any  # text, or an instance of the agent's output_type
    tool_calls: list[ToolCall]
    seconds: float

    @property
    def report(self) -> str:
        return str(self.output).strip()


def build_agent(
    name: str,
    instructions: str,
    tools: list[Tool] | None = None,
    output_type: type | None = None,
    # What happens after each tool step. The SDK's default lets the model read
    # the tool outputs and go on; a function can end the run there instead.
    tool_use_behavior: ToolsToFinalOutputFunction
    | Literal["run_llm_again"] = "run_llm_again",
) -> Agent:
    """Return an agent on the configured model."""
    return Agent(
        name=name,
        instructions=instructions,
        tools=tools or [],
        model=MODEL_NAME,
        # Strict mode is too demanding for small models: plans fail validation.
        output_type=(
            AgentOutputSchema(output_type, strict_json_schema=False)
            if output_type
            else None
        ),
        tool_use_behavior=tool_use_behavior,
    )


def collect_tool_calls(result: RunResult) -> list[ToolCall]:
    """Return the run's tool calls with their outputs, in call order."""
    names = {
        item.call_id: item.tool_name
        for item in result.new_items
        if isinstance(item, ToolCallItem)
    }
    tool_calls = []
    for item in result.new_items:
        if isinstance(item, ToolCallOutputItem):
            # Our tools are all function tools, whose outputs are dicts.
            call_id = cast(dict[str, Any], item.raw_item)["call_id"]
            tool_calls.append(ToolCall(str(names[call_id]), str(item.output)))
    return tool_calls


def read_latest_input(agent_input: str | list[TResponseInputItem]) -> str:
    """Return the agent's input, or the newest message of a dialogue."""
    if isinstance(agent_input, str):
        return agent_input
    # The planner gets the whole dialogue; its newest message is the turn's.
    newest_item = cast(dict[str, Any], agent_input[-1]) if agent_input else {}
    return str(newest_item.get("content", ""))


def remove_thoughts(text: str) -> str:
    """Return the text without the model's reasoning blocks."""
    return THOUGHT_BLOCK.sub("", text).strip()


def format_output(final_output: object) -> str:
    """Return an agent's final output as text: a plan becomes its JSON."""
    if isinstance(final_output, BaseModel):
        return final_output.model_dump_json()
    return str(final_output)


async def run_agent(
    agent: Agent, agent_input: str | list[TResponseInputItem]
) -> AgentRun:
    """Run one agent to its final output."""
    pool = llm_pool.load_pool()
    # With a secondary provider, the run's model requests go through the
    # pool. The agent stays as it was built: the run config replaces its model.
    failover_model = llm_pool.FailoverModel(pool) if pool else None
    started_at = time.perf_counter()
    result = await Runner.run(
        agent,
        agent_input,
        max_turns=MAX_AGENT_TURNS,
        run_config=RunConfig(model=failover_model) if failover_model else None,
    )
    elapsed_seconds = time.perf_counter() - started_at
    seconds = round(elapsed_seconds, 2)
    final_output = (
        remove_thoughts(result.final_output)
        if isinstance(result.final_output, str)
        else result.final_output
    )
    tool_calls = collect_tool_calls(result)
    usage = result.context_wrapper.usage
    if failover_model and failover_model.last_provider:
        provider = failover_model.last_provider.name
        model = failover_model.last_provider.model_name
        cost_usd = failover_model.cost_usd
    else:
        # A single provider: the one setup_model() connected.
        provider, model = llm_pool.PRIMARY, str(agent.model)
        cost_usd = llm_pool.count_cost_usd(
            tokens=usage.input_tokens + usage.output_tokens,
            price_usd_per_1m=config.LLM_PRICE_USD_PER_1M,
        )
    # The trace id comes from the log context, so callers don't pass it.
    await telemetry.record_llm_call(
        trace_id=read_trace_id(),
        agent=agent.name,
        model=model,
        provider=provider,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=cost_usd,
        latency_ms=round(elapsed_seconds * 1000),
    )
    if not str(final_output).strip():
        # After a tool call small models sometimes end with an empty message.
        logger.warning("llm_run_empty_output", agent=agent.name)
    logger.info(
        "llm_run_completed",
        agent=agent.name,
        provider=provider,
        seconds=seconds,
        llm_calls=len(result.raw_responses),
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        tools=[call.name for call in tool_calls],
    )
    # Development only: the texts hold personal data, so they stay at debug.
    logger.debug(
        "llm_run_text",
        agent=agent.name,
        input=shorten_for_log(read_latest_input(agent_input)),
        output=shorten_for_log(format_output(final_output)),
    )
    return AgentRun(final_output, tool_calls, seconds)
