"""The provider pool's failover policy, through the model an agent run gets.

Stub models answer for the providers, and a fake clock stands in for time, so
no network or waiting is needed.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from agents import Model, ModelResponse, ModelSettings, ModelTracing, Usage
from agents.items import TResponseStreamEvent
from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError

from api.adapters.llm_pool import (
    PRIMARY,
    SECONDARY,
    FailoverModel,
    NoProviderAvailableError,
    Provider,
    ProviderPool,
)

COOLDOWN_SEC = 60
REQUEST = httpx2.Request("POST", "http://llm.test/v1/chat/completions")


def make_answer(*, tokens: int) -> ModelResponse:
    """Return a model answer that used this many tokens."""
    usage = Usage(requests=1, input_tokens=tokens, output_tokens=0)
    return ModelResponse(output=[], usage=usage, response_id=None)


def make_status_error(status: int) -> APIStatusError:
    """Return the error a provider's HTTP answer with this status raises."""
    response = httpx2.Response(status, request=REQUEST)
    return APIStatusError("failed", response=response, body=None)


class StubModel(Model):
    """A provider's model: it gives its current answer or raises it."""

    def __init__(self, answer: ModelResponse | APIError) -> None:
        self.answer = answer
        self.request_count = 0

    async def get_response(self, *_args: Any, **_kwargs: Any) -> ModelResponse:
        self.request_count += 1
        if isinstance(self.answer, APIError):
            raise self.answer
        return self.answer

    def stream_response(
        self, *_args: Any, **_kwargs: Any
    ) -> AsyncIterator[TResponseStreamEvent]:
        raise NotImplementedError


class FakeClock:
    """A clock that stands still until a test moves it."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def make_pool(
    primary: StubModel, secondary: StubModel, clock: FakeClock
) -> ProviderPool:
    """Return a pool of the two stub models; the secondary is cheaper."""
    providers = [
        Provider(
            name=PRIMARY,
            model_name="primary-model",
            model=primary,
            price_usd_per_1m=60,
        ),
        Provider(
            name=SECONDARY,
            model_name="secondary-model",
            model=secondary,
            price_usd_per_1m=30,
        ),
    ]
    return ProviderPool(providers, cooldown_sec=COOLDOWN_SEC, clock=clock)


def ask(failover_model: FailoverModel) -> ModelResponse:
    """Send one model request, the way the SDK does during a run."""
    return asyncio.run(
        failover_model.get_response(
            system_instructions=None,
            input="what plan am I on?",
            model_settings=ModelSettings(),
            tools=[],
            output_schema=None,
            handoffs=[],
            tracing=ModelTracing.DISABLED,
            previous_response_id=None,
            conversation_id=None,
            prompt=None,
        )
    )


@pytest.mark.parametrize(
    ("error", "is_switched"),
    [
        pytest.param(make_status_error(429), True, id="429"),
        pytest.param(make_status_error(500), True, id="500"),
        pytest.param(make_status_error(503), True, id="503"),
        pytest.param(APITimeoutError(request=REQUEST), True, id="timeout"),
        pytest.param(APIConnectionError(request=REQUEST), True, id="network"),
        pytest.param(make_status_error(400), False, id="400"),
        pytest.param(make_status_error(401), False, id="401"),
        pytest.param(make_status_error(403), False, id="403"),
        pytest.param(make_status_error(404), False, id="404"),
    ],
)
def test_only_provider_failures_switch(error: APIError, is_switched: bool):
    """429, 5xx, a timeout or a network error go to the next provider.

    Every other error is raised at once: the request itself is wrong.
    """
    secondary = StubModel(make_answer(tokens=100))
    pool = make_pool(StubModel(error), secondary, FakeClock())
    failover_model = FailoverModel(pool)

    if is_switched:
        ask(failover_model)
        assert failover_model.last_provider == pool.providers[1]
    else:
        with pytest.raises(type(error)):
            ask(failover_model)
        assert secondary.request_count == 0


def test_failed_provider_sits_out_its_cooldown():
    """A primary that failed gets no request until its cooldown ends."""
    clock = FakeClock()
    primary = StubModel(make_status_error(503))
    pool = make_pool(primary, StubModel(make_answer(tokens=100)), clock)

    ask(FailoverModel(pool))
    # The primary works again, but it is still cooling down.
    primary.answer = make_answer(tokens=100)
    clock.now = COOLDOWN_SEC - 1
    still_cooling = FailoverModel(pool)
    ask(still_cooling)
    clock.now = COOLDOWN_SEC
    cooled_down = FailoverModel(pool)
    ask(cooled_down)

    assert still_cooling.last_provider == pool.providers[1]
    assert cooled_down.last_provider == pool.providers[0]
    assert primary.request_count == 2


def test_no_provider_left_raises():
    """With both providers failed, requests in the cooldown ask nobody."""
    clock = FakeClock()
    primary = StubModel(make_status_error(503))
    secondary = StubModel(make_status_error(429))
    pool = make_pool(primary, secondary, clock)

    with pytest.raises(NoProviderAvailableError):
        ask(FailoverModel(pool))
    clock.now = 1
    with pytest.raises(NoProviderAvailableError):
        ask(FailoverModel(pool))

    assert (primary.request_count, secondary.request_count) == (1, 1)


def test_run_cost_counts_each_answer_at_its_providers_price():
    """A run the primary began and the secondary ended: each at its price."""
    primary = StubModel(make_answer(tokens=1000))
    pool = make_pool(primary, StubModel(make_answer(tokens=2000)), FakeClock())
    failover_model = FailoverModel(pool)

    ask(failover_model)
    primary.answer = make_status_error(503)
    ask(failover_model)

    # 1000 tokens at 60 ₽ per million, then 2000 at 30 ₽.
    assert failover_model.cost_usd == pytest.approx(0.06 + 0.06)
    assert failover_model.last_provider == pool.providers[1]
