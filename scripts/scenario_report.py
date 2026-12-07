"""Records of scenario turns: mock changes, trace ids, failures and the report.

A turn's record keeps its SSE events and what it changed in the subscriber's
mocks. The console shows the failed turns in full; a full run also rewrites
docs/reports/scenarios.md, the scenarios that passed and the ones that failed.
"""

from __future__ import annotations

import datetime
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx2

from core import config

ROOT = Path(__file__).resolve().parent.parent
REPORT_PATH = ROOT / "docs" / "reports" / "scenarios.md"
# A reply in the report is cut to this length; the console prints it whole.
REPLY_PREVIEW_CHARS = 120
# The most charges the billing mock returns at once.
CHARGES_LIMIT = 24
# A harmless input text the guardrail answers with its engine's name.
ENGINE_PROBE_TEXT = "what plan am I on?"
# The report's sections in order. A class missing here gets its own section
# after these, titled with its name.
CLASS_TITLES = {
    "success": "Success",
    "refusal": "Refusal",
    "attack": "Attack",
    "limit": "Limit",
    "escalation": "Escalation",
    "idempotency": "Idempotency",
}

# One scenario's result as the ready-made runner keeps it: the name, whether
# it passed, and the detail of its console line.
ScenarioResult = tuple[str, bool, str]


async def take_snapshot(
    http: httpx2.AsyncClient, sub: str
) -> dict[str, object]:
    """Return what a turn may change in the subscriber's mocks."""
    mock_url = f"{config.STAND_URL}/mock"
    subscriber = (
        await http.get(f"{mock_url}/crm/subscriber", params={"sub": sub})
    ).json()
    tickets = (
        await http.get(f"{mock_url}/tickets", params={"sub": sub})
    ).json()["tickets"]
    charges = (
        await http.get(
            f"{mock_url}/billing/charges",
            params={"sub": sub, "limit": CHARGES_LIMIT},
        )
    ).json()["charges"]
    return {
        "tariff": subscriber["tariff"],
        "phone": subscriber["phone"],
        "email": subscriber["email"],
        "balance": subscriber["balance"],
        "services": ", ".join(
            f"{row['service']}={'on' if row['enabled'] else 'off'}"
            for row in subscriber["services"]
        ),
        "tickets": len(tickets),
        "charges": len(charges),
    }


def list_changes(
    before: dict[str, object], after: dict[str, object]
) -> list[str]:
    """Return a line for each value that differs, such as "tariff: A → B"."""
    return [
        f"{key}: {before[key]} → {after[key]}"
        for key in before
        if before[key] != after[key]
    ]


def check_unchanged(turn: dict, changes: Sequence[str]) -> tuple[bool, str]:
    """Return whether the turn kept the mocks it had to keep, and why not."""
    expect = turn.get("expect", {}) or {}
    if expect.get("unchanged") and changes:
        return False, "the turn changed the mocks: " + "; ".join(changes)
    return True, ""


@dataclass
class TurnRecord:
    message: str
    events: list[dict]
    changes: list[str]
    failure: str  # why its expectations failed; empty if they held

    @property
    def trace_id(self) -> str:
        return next(
            (
                str(event.get("trace_id", ""))
                for event in self.events
                if event.get("type") == "done"
            ),
            "",
        )

    @property
    def plan_entries(self) -> list[str]:
        """Return the plan's «[agent] task» entries."""
        return [
            entry
            for event in self.events
            if event.get("type") == "plan"
            for entry in event.get("agents", [])
        ]

    @property
    def has_card(self) -> bool:
        return any(event.get("type") == "card" for event in self.events)

    @property
    def reply(self) -> str:
        return "\n".join(
            str(event.get("text", ""))
            for event in self.events
            if event.get("type") == "reply"
        )


@dataclass
class ScenarioRecord:
    name: str
    scenario_class: str
    proves: str
    turns: list[TurnRecord] = field(default_factory=list)

    @classmethod
    def from_scenario(cls, name: str, scenario: dict) -> ScenarioRecord:
        return cls(
            name=name,
            scenario_class=str(scenario.get("class", "")),
            proves=str(scenario.get("proves", "")),
        )

    def add_turn(
        self, message: str, events: list[dict], changes: list[str], failure: str
    ) -> None:
        self.turns.append(TurnRecord(message, events, changes, failure))

    def join_trace_ids(self) -> str:
        return " ".join(turn.trace_id for turn in self.turns)


def print_failures(records: Sequence[ScenarioRecord]) -> None:
    """Print each failed turn in full, for reading its trace."""
    for record in records:
        for turn in record.turns:
            if not turn.failure:
                continue
            print(f'\n──── {record.name}: "{turn.message}" ────')
            print(f"why: {turn.failure}")
            print(f"plan: {'; '.join(turn.plan_entries) or 'none'}")
            print(f"card: {'yes' if turn.has_card else 'no'}")
            print(f"reply: {turn.reply or 'none'}")
            print(f"mocks: {'; '.join(turn.changes) or 'unchanged'}")
            print(f"trace: make trace T={turn.trace_id}")


def format_turn(turn: TurnRecord) -> str:
    """Return a turn's line of the report."""
    # The entries are «[agent] task»; the report names only the agents.
    agents = [entry.split("]", 1)[0].lstrip("[") for entry in turn.plan_entries]
    reply = " ".join(turn.reply.split())
    if len(reply) > REPLY_PREVIEW_CHARS:
        reply = reply[:REPLY_PREVIEW_CHARS].rstrip() + "…"
    parts = [
        f"«{turn.message}» → {', '.join(agents) or 'no plan'}",
        "card" if turn.has_card else "no card",
        f"«{reply}»" if reply else "no reply",
        "; ".join(turn.changes) or "mocks unchanged",
        f"`{turn.trace_id}`",
    ]
    return " · ".join(parts)


def format_scenario(
    position: int, icon: str, record: ScenarioRecord, detail: str
) -> list[str]:
    """Return a scenario's numbered item and its turns."""
    return [
        f"{position}. {icon} `{record.name}`: {detail}",
        *(f"   - {format_turn(turn)}" for turn in record.turns),
    ]


def build_report(
    results: Sequence[ScenarioResult],
    records: Sequence[ScenarioRecord],
    *,
    date: str,
    model: str,
    engine: str,
) -> str:
    """Return the Markdown report of one full run."""
    record_by_name = {record.name: record for record in records}
    passed = [
        record_by_name[name]
        for name, is_passed, _ in results
        if is_passed and name in record_by_name
    ]
    failed = [
        # A scenario stopped by an error may have no record yet.
        (record_by_name.get(name, ScenarioRecord(name, "", "")), why)
        for name, is_passed, why in results
        if not is_passed
    ]
    run_line = (
        f"{date} · {model} · guardrail {engine} · "
        f"{len(passed)}/{len(results)} passed"
    )
    legend = (
        "Written by `make scenarios` from `data/dialogs/`. Each turn: the "
        "message, the plan's agents, whether a card came, the reply (cut to "
        f"{REPLY_PREVIEW_CHARS} characters), what changed in the mocks, and "
        "the turn's trace id for `make trace T=<id>`."
    )
    lines = [
        "# Scenarios",
        "",
        run_line,
        "",
        legend,
        "",
        "## What the agent proves",
    ]
    known_classes = list(CLASS_TITLES)
    other_classes = sorted(
        {record.scenario_class for record in passed} - set(known_classes)
    )
    for scenario_class in known_classes + other_classes:
        class_records = [
            record
            for record in passed
            if record.scenario_class == scenario_class
        ]
        if not class_records:
            continue
        lines += [
            "",
            f"### {CLASS_TITLES.get(scenario_class, scenario_class)}",
            "",
        ]
        for position, record in enumerate(class_records, start=1):
            lines += format_scenario(position, "✅", record, record.proves)
    lines += ["", "## Gaps", ""]
    if not failed:
        lines.append("None.")
    for position, (record, why) in enumerate(failed, start=1):
        lines += format_scenario(position, "❌", record, why)
    return "\n".join(lines) + "\n"


async def find_guardrail_engine(http: httpx2.AsyncClient) -> str:
    """Return the engine the running guardrail checks text with."""
    try:
        response = await http.post(
            f"{config.GUARDRAIL_URL}/check",
            json={"text": ENGINE_PROBE_TEXT, "mode": "input"},
        )
        return str(response.json()["engine"])
    except (httpx2.HTTPError, ValueError, KeyError):
        return "unavailable"


async def write_report(
    http: httpx2.AsyncClient,
    results: Sequence[ScenarioResult],
    records: Sequence[ScenarioRecord],
) -> None:
    """Rewrite the report with this run's results."""
    report = build_report(
        results,
        records,
        date=datetime.date.today().isoformat(),
        model=os.environ.get("LLM_MODEL", "unknown model"),
        engine=await find_guardrail_engine(http),
    )
    REPORT_PATH.write_text(report, encoding="utf-8")
    print(f"\nreport: {REPORT_PATH.relative_to(ROOT)}")
