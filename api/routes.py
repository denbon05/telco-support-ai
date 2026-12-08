"""HTTP boundary of the chat: sessions, the SSE stream of a turn, card buttons."""

from __future__ import annotations

import asyncio
import json
import traceback
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from api import sessions
from api.adapters import llm_pool
from api.agents import llm
from api.repositories.cards import CardState
from api.sessions import Session
from api.turn import card_answers, messages, run
from api.turn.answers import CardAnswer
from core import db
from core.logging import get_logger, read_trace_id

logger = get_logger(__name__)

LOGGED_STACK_FRAMES = 5

# The event loop keeps only weak references to tasks, and a turn must outlive
# the stream that started it.
RUNNING_TURNS: set[asyncio.Task[None]] = set()


class SessionRequest(BaseModel):
    user: str


class ChatRequest(BaseModel):
    session_id: str
    message: str


class DecisionRequest(BaseModel):
    """A press of a card button."""

    session_id: str
    answer: Literal["yes", "no"]


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
    llm.setup_model()
    # Built now, so a wrong secondary setup stops the start, not a turn.
    llm_pool.load_pool()
    async with db.open_pool():
        yield


app = FastAPI(lifespan=lifespan)
# The web chat is served by the stand, on another port.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def format_sse_event(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def extract_stack_frames(error: Exception) -> list[str]:
    """Return where the error happened, without the exception's text."""
    frames = traceback.extract_tb(error.__traceback__)[-LOGGED_STACK_FRAMES:]
    return [
        f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
        for frame in frames
    ]


async def drive_turn(
    session: Session, message: str, queue: asyncio.Queue[dict]
) -> None:
    """Run one turn. A failed turn is an event, the session keeps working."""
    try:
        await run.run_turn(session, message, queue.put)
    except Exception as error:  # noqa: BLE001 -- any failure must end as an event
        await queue.put({"type": "error", "detail": messages.TURN_FAILED})
        # No exception text: a plan validation error quotes the model's output.
        logger.error(
            "turn_failed",
            error_type=type(error).__name__,
            frames=extract_stack_frames(error),
        )
    finally:
        # The turn's id in the journals, for a support request or `make trace`.
        # It is random and opens nothing by itself. run_turn bound it to this
        # task's log context, so it is there even when the turn failed.
        await queue.put({"type": "done", "trace_id": read_trace_id()})


async def stream_turn(session: Session, message: str) -> AsyncGenerator[str]:
    """Yield the events of one turn as SSE."""
    queue: asyncio.Queue[dict] = asyncio.Queue()
    # A separate task, so a client disconnect stops this stream and not the
    # turn: cancelled between the billing call and the audit record, an action
    # would be done and unrecorded.
    turn = asyncio.create_task(drive_turn(session, message, queue))
    RUNNING_TURNS.add(turn)
    turn.add_done_callback(RUNNING_TURNS.discard)
    while True:
        event = await queue.get()
        yield format_sse_event(event)
        if event["type"] == "done":
            return


async def stream_unknown_session() -> AsyncGenerator[str]:
    # An event and not a 404: the web chat reads only the stream.
    yield format_sse_event(
        {"type": "error", "detail": messages.UNKNOWN_SESSION}
    )
    yield format_sse_event({"type": "done"})


@app.get("/api/health")
async def check_health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/session")
async def open_session(request: SessionRequest) -> JSONResponse:
    try:
        session = await sessions.open_session(request.user)
    except KeyError:
        # POST-QA: return 422, the body is valid JSON with an unknown value.
        return JSONResponse({"error": messages.UNKNOWN_USER}, status_code=400)
    return JSONResponse(
        {
            "session_id": session.session_id,
            "name": session.user.name,
            "role": session.user.role,
            # The tool filter: only the tools the session's agents may get.
            "visible_tools": session.list_visible_tools(),
        }
    )


@app.post("/api/chat")
async def chat(request: ChatRequest) -> StreamingResponse:
    session = sessions.get(request.session_id)
    events = (
        stream_turn(session, request.message)
        if session is not None
        else stream_unknown_session()
    )
    return StreamingResponse(events, media_type="text/event-stream")


@app.post("/api/cards/{pending_id}/decision")
async def decide_card(
    pending_id: str, request: DecisionRequest
) -> JSONResponse:
    """Confirm or cancel a card and return the reply text."""
    session = sessions.get(request.session_id)
    answer = CardAnswer(request.answer)
    reply = (
        await card_answers.decide_card(session, pending_id, answer)
        if session is not None
        else None
    )
    if reply is None:
        # The web chat shows `text` whatever the status.
        return JSONResponse(
            {"text": messages.CARD_NOT_FOUND, "outcome": "not_found"},
            status_code=404,
        )
    outcome = (
        CardState.CONFIRMED if answer is CardAnswer.YES else CardState.REJECTED
    )
    return JSONResponse({"text": reply, "outcome": str(outcome)})
