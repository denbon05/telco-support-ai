"""A pool of LLM providers: a model request that fails moves to the next one.

The pool sits under the agents. For each agent run, run_agent hands the SDK a
FailoverModel, and every request the SDK sends to the model during the run
goes through ProviderPool.call. Agents are built once and never learn which
provider answered.

Failover works per request, not per run. Say a run has called a tool that
created a confirmation card, and the next request fails: that request goes to
the next provider with the same history. Rerunning the whole run there would
call the tool again and create a second card.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from functools import cache

import httpx2
from agents import (
    AgentOutputSchemaBase,
    Handoff,
    Model,
    ModelResponse,
    ModelSettings,
    ModelTracing,
    OpenAIChatCompletionsModel,
    Tool,
    TResponseInputItem,
    Usage,
)
from agents.items import TResponseStreamEvent
from openai import (
    APIConnectionError,
    APIError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
)
from openai.types.responses.response_prompt_param import ResponsePromptParam

from core import config
from core.logging import get_logger

logger = get_logger(__name__)

# The provider names that llm_calls records.
PRIMARY = "primary"
SECONDARY = "secondary"


@dataclass(frozen=True, kw_only=True)
class Provider:
    """An OpenAI-compatible endpoint and the model it serves."""

    name: str
    model_name: str
    # The SDK's model object, bound to this endpoint's client.
    model: Model
    price_usd_per_1m: float


class NoProviderAvailableError(Exception):
    """Every provider failed the request or is in its cooldown."""


def describe_error(error: APIError) -> str:
    """Return a short name for a failed request, such as http_503."""
    if isinstance(error, APIStatusError):
        return f"http_{error.status_code}"
    # A timeout is a connection error too, so it is checked first.
    if isinstance(error, APITimeoutError):
        return "timeout"
    if isinstance(error, APIConnectionError):
        return "connection"
    return type(error).__name__


def is_worth_switching(error: APIError) -> bool:
    """Return whether another provider may answer the request this one failed.

    It may when the provider is the problem: overloaded (429), broken (5xx),
    too slow (a timeout) or out of reach (a network error; a stopped server
    refuses the connection). It may not when the request or the setup is the
    problem (400, 401, 403 and every other answer): the other provider would
    send the same 400 back, and switching would hide a wrong key.
    """
    if isinstance(error, APIStatusError):
        return error.status_code == 429 or error.status_code >= 500
    # APITimeoutError is an APIConnectionError too.
    return isinstance(error, APIConnectionError)


class ProviderPool:
    """Providers in order of preference; one that fails sits out a while."""

    def __init__(
        self,
        providers: list[Provider],
        *,
        cooldown_sec: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.providers = providers
        self.cooldown_sec = cooldown_sec
        # Seconds from time.monotonic by default, which, unlike the wall
        # clock, never jumps when the system time changes. Tests pass a clock
        # they move by hand.
        self.clock = clock
        # When the cooldown of each provider that failed ends, by name.
        self.cooldown_ends: dict[str, float] = {}

    async def call[T](self, fn: Callable[[Provider], Awaitable[T]]) -> T:
        """Return what fn returns for the first provider that answers.

        Raise NoProviderAvailableError when none of them does.
        """
        last_error: APIError | None = None
        # One pass in order: each provider gets the request at most once, and
        # the primary always comes first while it is in the pool.
        for provider in self.providers:
            if self.clock() < self.cooldown_ends.get(provider.name, 0.0):
                # Cooling down: a server that just failed doesn't get every
                # request of the next seconds. Once the cooldown ends, the
                # provider is back. There is no random delay (jitter) or
                # single trial request first, as a busy production pool would
                # have: this pool never waits, so nothing piles up to spread.
                continue
            try:
                return await fn(provider)
            except APIError as error:
                if not is_worth_switching(error):
                    logger.warning(
                        "llm_request_rejected",
                        provider=provider.name,
                        reason=describe_error(error),
                    )
                    raise
                self.cooldown_ends[provider.name] = (
                    self.clock() + self.cooldown_sec
                )
                logger.warning(
                    "llm_provider_failed",
                    provider=provider.name,
                    reason=describe_error(error),
                    cooldown_sec=self.cooldown_sec,
                )
                last_error = error
        raise NoProviderAvailableError(
            "every provider failed or is cooling down"
        ) from last_error


def count_cost_usd(*, tokens: int, price_usd_per_1m: float) -> float:
    """Return what this many tokens cost at a price per million tokens."""
    return tokens * price_usd_per_1m / 1_000_000


class FailoverModel(Model):
    """The model of one agent run: each request goes through the pool.

    It keeps what llm_calls needs: the provider of the last answer and the
    cost of all answers, each at its own provider's price.
    """

    def __init__(self, pool: ProviderPool) -> None:
        self.pool = pool
        self.last_provider: Provider | None = None
        self.cost_usd = 0.0

    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],  # the SDK passes it by name
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: ResponsePromptParam | None,
    ) -> ModelResponse:
        """Return the answer of the first provider in the pool that gives one."""

        async def ask(provider: Provider) -> ModelResponse:
            response = await provider.model.get_response(
                system_instructions=system_instructions,
                input=input,
                model_settings=model_settings,
                tools=tools,
                output_schema=output_schema,
                handoffs=handoffs,
                tracing=tracing,
                previous_response_id=previous_response_id,
                conversation_id=conversation_id,
                prompt=prompt,
            )
            self.record_answer(provider, response.usage)
            return response

        return await self.pool.call(ask)

    def stream_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        *,
        previous_response_id: str | None,
        conversation_id: str | None,
        prompt: ResponsePromptParam | None,
    ) -> AsyncIterator[TResponseStreamEvent]:
        """Not supported: the app runs agents without streaming."""
        raise NotImplementedError("FailoverModel doesn't stream")

    def record_answer(self, provider: Provider, usage: Usage) -> None:
        """Remember the provider that answered and add the answer's cost."""
        self.last_provider = provider
        self.cost_usd += count_cost_usd(
            tokens=usage.input_tokens + usage.output_tokens,
            price_usd_per_1m=provider.price_usd_per_1m,
        )


def build_provider(
    *,
    name: str,
    base_url: str,
    model_name: str,
    api_key: str,
    price_usd_per_1m: float,
) -> Provider:
    """Return a provider whose client leaves every retry to the pool."""
    client = AsyncOpenAI(
        base_url=base_url,
        api_key=api_key,
        # No retries of the client's own, so the pool is the only retry
        # layer. Otherwise a failing request would stay on this provider:
        # after a 429 the client first sleeps for the server's Retry-After.
        max_retries=0,
        http_client=httpx2.AsyncClient(
            trust_env=False, timeout=config.LLM_TIMEOUT_SEC
        ),
    )
    return Provider(
        name=name,
        model_name=model_name,
        model=OpenAIChatCompletionsModel(
            model=model_name, openai_client=client
        ),
        price_usd_per_1m=price_usd_per_1m,
    )


@cache
def load_pool() -> ProviderPool | None:
    """Return the pool of the providers in .env; None without a secondary."""
    if not config.LLM_SECONDARY_BASE_URL:
        logger.debug("llm_pool secondary URL not configured, skipping")
        return None
    if not config.LLM_SECONDARY_MODEL:
        raise SystemExit(
            "LLM_SECONDARY_BASE_URL is set without LLM_SECONDARY_MODEL: "
            "set both in .env"
        )
    providers = [
        build_provider(
            name=PRIMARY,
            base_url=config.LLM_BASE_URL,
            model_name=config.LLM_MODEL,
            api_key=config.LLM_API_KEY,
            price_usd_per_1m=config.LLM_PRICE_USD_PER_1M,
        ),
        build_provider(
            name=SECONDARY,
            base_url=config.LLM_SECONDARY_BASE_URL,
            model_name=config.LLM_SECONDARY_MODEL,
            api_key=config.LLM_SECONDARY_API_KEY,
            price_usd_per_1m=config.LLM_SECONDARY_PRICE_USD_PER_1M,
        ),
    ]
    logger.info(
        "llm_pool_ready",
        models=[provider.model_name for provider in providers],
        cooldown_sec=config.LLM_FAILOVER_COOLDOWN_SEC,
    )
    return ProviderPool(
        providers, cooldown_sec=config.LLM_FAILOVER_COOLDOWN_SEC
    )
