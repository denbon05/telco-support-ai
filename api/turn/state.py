"""One turn's state: its chat session, its trace id and what the turn did."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from api.sessions import Session
from core.logging import make_trace_id

# For type hints only: the planner imports the workers, which import Turn
# from here, so a regular import would be a cycle.
if TYPE_CHECKING:
    from api.agents.planner import DroppedStep


@dataclass
class Turn:
    """A subscriber message or a card button press, and the state it changes."""

    session: Session
    trace_id: str = field(default_factory=make_trace_id)
    # Whether the guardrail answered on this turn: every stage of a card asks
    # the policy with it. The turn's input check sets it before its first
    # policy request.
    guard_ok: bool = True
    used_tools: list[str] = field(default_factory=list)
    dropped_steps: list[DroppedStep] = field(default_factory=list)

    def record_tool_use(self, tool: str) -> None:
        self.used_tools.append(tool)
