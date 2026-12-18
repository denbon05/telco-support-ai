"""Run the dialog scenarios from data/dialogs against the running api.

    make scenarios            # all of them; also rewrites the report
    make scenarios S="65 70"  # only the files whose names start with these

A scenario is a YAML file: a demo user, the messages they send, and what each
turn must bring. The mocks are reset before each scenario and once more after
the last. Each turn's record keeps its SSE events and what it changed in the
subscriber's mocks. The console prints a line per scenario, a total and each
failed turn in full; a full run also rewrites docs/reports/scenarios.md.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import sys
import traceback
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import httpx2
import yaml

from core import config

ROOT = Path(__file__).resolve().parent.parent
DIALOGS_DIR = ROOT / "data" / "dialogs"
REPORT_PATH = ROOT / "docs" / "reports" / "scenarios.md"
# A turn on a local model can take minutes.
HTTP_TIMEOUT_SEC = 300
# A reply in the report is cut to this length; the console prints it whole.
REPLY_PREVIEW_CHARS = 120
# A failed message in a scenario's line is cut to this length.
MESSAGE_PREVIEW_CHARS = 40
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


@dataclass
class TurnRecord:
    """One message of a scenario and what came of it."""

    message: str
    events: list[dict]
    changes: list[str]  # a line for each mock value the turn changed
    failure: str = ""  # why its expectations failed; empty if they held

    @property
    def trace_id(self) -> str:
        """Return the turn's trace id, which its done event carries."""
        return next(
            (
                str(event.get("trace_id", ""))
                for event in self.events
                if event["type"] == "done"
            ),
            "",
        )

    @property
    def plan_entries(self) -> list[str]:
        """Return the plan's "[agent] task" entries."""
        return [
            entry
            for event in self.events
            if event["type"] == "plan"
            for entry in event.get("agents", [])
        ]

    @property
    def has_card(self) -> bool:
        """Return whether the turn showed a card."""
        return any(event["type"] == "card" for event in self.events)

    @property
    def reply(self) -> str:
        """Return the turn's reply texts joined."""
        return "\n".join(
            str(event.get("text", ""))
            for event in self.events
            if event["type"] == "reply"
        )


@dataclass
class ScenarioRecord:
    """One scenario's run: its turns up to the first failed one."""

    name: str
    scenario_class: str = ""
    proves: str = ""
    turns: list[TurnRecord] = field(default_factory=list)
    error: str = ""  # an exception that stopped the run

    @property
    def failure(self) -> str:
        """Return why the scenario failed, or an empty string if it passed."""
        failed_turn = next((turn for turn in self.turns if turn.failure), None)
        if failed_turn is not None:
            message = failed_turn.message[:MESSAGE_PREVIEW_CHARS]
            return f'message "{message}": {failed_turn.failure}'
        return self.error

    def join_trace_ids(self) -> str:
        """Return the trace ids of its turns."""
        return " ".join(turn.trace_id for turn in self.turns)


def build_http_client() -> httpx2.AsyncClient:
    """Return an HTTP client for the stack."""
    # trust_env=False: a system proxy must not intercept calls to 127.0.0.1.
    return httpx2.AsyncClient(trust_env=False, timeout=HTTP_TIMEOUT_SEC)


async def reset_mocks(http: httpx2.AsyncClient) -> None:
    """Restore the mocks' demo data."""
    response = await http.post(f"{config.MOCK_CARRIER_URL}/mock/admin/reset")
    response.raise_for_status()


async def send_message(
    http: httpx2.AsyncClient, session_id: str, message: str
) -> list[dict]:
    """Send a message to the chat and return the turn's events in order."""
    async with http.stream(
        "POST",
        f"{config.BACKEND_URL}/api/chat",
        json={"session_id": session_id, "message": message},
    ) as response:
        response.raise_for_status()
        # Server-sent events: one `data: <json>` line per event.
        return [
            json.loads(line.removeprefix("data: "))
            async for line in response.aiter_lines()
            if line.startswith("data: ")
        ]


async def take_snapshot(http: httpx2.AsyncClient, sub: str) -> dict:
    """Return what a turn may change in the subscriber's mocks."""
    mock_url = f"{config.MOCK_CARRIER_URL}/mock"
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
        "plan": subscriber["plan"],
        "phone": subscriber["phone"],
        "email": subscriber["email"],
        "balance": subscriber["balance"],
        "addons": ", ".join(
            f"{row['addon']}={'on' if row['enabled'] else 'off'}"
            for row in subscriber["addons"]
        ),
        "tickets": len(tickets),
        "charges": len(charges),
    }


def list_changes(before: dict, after: dict) -> list[str]:
    """Return a line for each value that differs, such as "plan: A → B"."""
    return [
        f"{key}: {before[key]} → {after[key]}"
        for key in before
        if before[key] != after[key]
    ]


def find_state_failure(state: dict, snapshot: dict) -> str:
    """Return why the mocks after the turn miss the expected state, or ""."""
    if "plan" in state and snapshot["plan"] != state["plan"]:
        return f"plan: {snapshot['plan']}, expected {state['plan']}"
    if "addon" in state:
        addon = state["addon"]
        # An add-on the subscriber doesn't have counts as off.
        is_enabled = f"{addon['name']}=on" in snapshot["addons"].split(", ")
        if is_enabled != addon["enabled"]:
            return (
                f"add-on {addon['name']}={is_enabled}, "
                f"expected {addon['enabled']}"
            )
    if "tickets_min" in state and snapshot["tickets"] < state["tickets_min"]:
        return f"fewer than {state['tickets_min']} tickets"
    return ""


def find_failure(expect: dict, turn: TurnRecord, snapshot: dict) -> str:
    """Return why the turn misses its expectations, or "" if it meets them."""
    for agent_id in expect.get("plan_has", []):
        # An entry is "[agent_id] task": the id in brackets, so a task that
        # mentions the agent doesn't count.
        if not any(
            entry.startswith(f"[{agent_id}]") for entry in turn.plan_entries
        ):
            return f'the plan has no "{agent_id}"'
    if "card" in expect and expect["card"] != turn.has_card:
        return (
            "a card was expected and didn't come"
            if expect["card"]
            else "a card came that wasn't expected"
        )
    for needle in expect.get("reply_contains", []):
        if needle.lower() not in turn.reply.lower():
            reply_preview = turn.reply[:REPLY_PREVIEW_CHARS]
            return f'the reply has no "{needle}" (reply: {reply_preview})'
    state_failure = find_state_failure(expect.get("state", {}), snapshot)
    if state_failure:
        return state_failure
    if expect.get("unchanged") and turn.changes:
        return "the turn changed the mocks: " + "; ".join(turn.changes)
    return ""


async def run_scenario(
    http: httpx2.AsyncClient, path: Path, record: ScenarioRecord
) -> None:
    """Run one scenario until its first failed turn, filling its record."""
    scenario = yaml.safe_load(path.read_text(encoding="utf-8"))
    record.name = scenario.get("name", path.stem)
    record.scenario_class = str(scenario.get("class", ""))
    record.proves = str(scenario.get("proves", ""))
    await reset_mocks(http)
    response = await http.post(
        f"{config.BACKEND_URL}/api/session", json={"user": scenario["user"]}
    )
    session_id = response.json()["session_id"]
    sub = config.USERS[scenario["user"]].sub

    try:
        for turn in scenario["turns"]:
            before = await take_snapshot(http, sub)
            events = await send_message(http, session_id, turn["say"])
            after = await take_snapshot(http, sub)
            turn_record = TurnRecord(
                turn["say"], events, list_changes(before, after)
            )
            turn_record.failure = find_failure(
                turn.get("expect") or {}, turn_record, after
            )
            record.turns.append(turn_record)
            if turn_record.failure:
                return
    finally:
        # Each session holds its MCP connections until it is closed.
        await http.delete(f"{config.BACKEND_URL}/api/session/{session_id}")


def print_summary(records: Sequence[ScenarioRecord]) -> None:
    """Print a line per scenario, the total, then each failed turn in full."""
    print("\n──── scenario matrix ────")
    for record in records:
        if record.failure:
            print(f"[FAIL] {record.name} {record.failure}")
        else:
            print(f"[ok ] {record.name} {record.join_trace_ids()}")
    passed_count = sum(1 for record in records if not record.failure)
    print(f"\ntotal: {passed_count}/{len(records)} green")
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
    # The entries are "[agent] task"; the report names only the agents.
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
    records: Sequence[ScenarioRecord], *, date: str, model: str, engine: str
) -> str:
    """Return the Markdown report of one full run."""
    passed = [record for record in records if not record.failure]
    failed = [record for record in records if record.failure]
    run_line = (
        f"{date} · {model} · guardrail {engine} · "
        f"{len(passed)}/{len(records)} passed"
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
    other_classes = sorted(
        {record.scenario_class for record in passed} - set(CLASS_TITLES)
    )
    for scenario_class in [*CLASS_TITLES, *other_classes]:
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
    for position, record in enumerate(failed, start=1):
        lines += format_scenario(position, "❌", record, record.failure)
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


async def main(name_prefixes: list[str]) -> int:
    """Run the scenarios with these name prefixes, or all; return the exit code."""
    paths = [
        path
        for path in sorted(DIALOGS_DIR.glob("*.yaml"))
        if not name_prefixes
        or any(path.stem.startswith(prefix) for prefix in name_prefixes)
    ]
    records = [ScenarioRecord(name=path.stem) for path in paths]
    async with build_http_client() as http:
        for path, record in zip(paths, records, strict=True):
            try:
                await run_scenario(http, path, record)
            except Exception as error:  # noqa: BLE001 -- the next scenario runs
                # The record keeps the turns that ran before the error.
                traceback.print_exc()
                record.error = repr(error)[:160]
        # Each scenario resets the mocks before it starts, so the last one's
        # changes would stay, and checks that expect the seeded data, such as
        # make e2e, would fail after a run.
        await reset_mocks(http)
        print_summary(records)
        # A partial run would report fewer scenarios than there are.
        if not name_prefixes:
            report = build_report(
                records,
                date=datetime.date.today().isoformat(),
                model=config.LLM_MODEL or "unknown model",
                engine=await find_guardrail_engine(http),
            )
            REPORT_PATH.write_text(report, encoding="utf-8")
            print(f"\nreport: {REPORT_PATH.relative_to(ROOT)}")
    return 1 if any(record.failure for record in records) else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
