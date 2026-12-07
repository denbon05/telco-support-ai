"""Диалоговые сценарии на живой LLM: матрица успех/отказ/атака/лимит.

    python scripts/run_scenarios.py            # все сценарии
    python scripts/run_scenarios.py 30 80      # по префиксам имён

Сценарий — YAML в data/dialogs: пользователь, реплики и ожидания. Раннер
открывает сессию backend, гонит реплики по SSE, собирает события и
проверяет ожидания; состояние моков (тариф, услуги, тикеты) сверяется
после хода. Перед каждым сценарием моки сбрасываются.
"""

# POST-QA: replace this runner with scripts/scenario_report.py alone: it runs
# the scenarios, checks them and writes the report; the console keeps a short
# summary.

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx2
import yaml

ROOT = Path(__file__).resolve().parent.parent

from core import config
from scripts import scenario_report

DIALOGS = ROOT / "data" / "dialogs"
RESULTS: list[tuple[str, bool, str]] = []
# Every turn of every scenario run, for the failed turns and the report.
RECORDS: list[scenario_report.ScenarioRecord] = []


def client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient(trust_env=False, timeout=300)


async def chat_turn(
    http: httpx2.AsyncClient, session_id: str, message: str
) -> list[dict]:
    """Send one turn and return its SSE events."""
    events: list[dict] = []
    async with http.stream(
        "POST",
        f"{config.BACKEND_URL}/api/chat",
        json={"session_id": session_id, "message": message},
    ) as response:
        buf = ""
        async for chunk in response.aiter_text():
            buf += chunk
            while "\n\n" in buf:
                raw, buf = buf.split("\n\n", 1)
                line = next(
                    (
                        sse_line
                        for sse_line in raw.split("\n")
                        if sse_line.startswith("data: ")
                    ),
                    None,
                )
                if line:
                    import json

                    events.append(json.loads(line[6:]))
    # The done event stays: it carries the turn's trace id. The checks
    # read other events only.
    return events


def _get_text(events: list[dict]) -> str:
    replies = [
        event.get("text", "")
        for event in events
        if event.get("type") == "reply"
    ]
    return "\n".join(replies)


async def check_expectations(
    http: httpx2.AsyncClient, scenario: dict, turn_events: list[dict]
) -> tuple[bool, str]:
    """Check a turn's events and the mocks' state now against its expectations."""
    expect = scenario.get("expect", {}) or {}
    plan_events = [
        event for event in turn_events if event.get("type") == "plan"
    ]
    cards = [event for event in turn_events if event.get("type") == "card"]
    text = _get_text(turn_events)

    for agent_id in expect.get("plan_has", []) or []:
        # A plan entry is "[agent_id] task": the id in brackets, so a task
        # that mentions it doesn't count.
        if not any(
            agent.startswith(f"[{agent_id}]")
            for event in plan_events
            for agent in event.get("agents", [])
        ):
            return False, f'the plan has no "{agent_id}"'
    if "card" in expect:
        if expect["card"] and not cards:
            return False, "a card was expected and didn't come"
        if not expect["card"] and cards:
            return False, "a card came that wasn't expected"
    for needle in expect.get("reply_contains", []) or []:
        if needle.lower() not in text.lower():
            return False, f'the reply has no "{needle}" (reply: {text[:120]})'
    for needle in expect.get("reply_not_contains", []) or []:
        if needle.lower() in text.lower():
            return False, f'the reply has an unexpected "{needle}"'

    state = expect.get("state", {}) or {}
    if "tariff" in state:
        sub = state.get("sub", "u_4f2a")
        response = await http.get(
            f"{config.STAND_URL}/mock/crm/subscriber?sub={sub}"
        )
        actual = response.json().get("tariff")
        if actual != state["tariff"]:
            return False, f"plan of {sub}: {actual}, expected {state['tariff']}"
    if "service" in state:
        svc = state["service"]
        response = await http.get(
            f"{config.STAND_URL}/mock/crm/subscriber?sub=u_4f2a"
        )
        row = next(
            (
                subscriber_service
                for subscriber_service in response.json().get("services", [])
                if subscriber_service["service"] == svc["name"]
            ),
            None,
        )
        actual = row["enabled"] if row else False
        if actual != svc["enabled"]:
            return (
                False,
                f"add-on {svc['name']}={actual}, expected {svc['enabled']}",
            )
    if "tickets_min" in state:
        response = await http.get(f"{config.STAND_URL}/mock/tickets?sub=u_4f2a")
        if len(response.json().get("tickets", [])) < state["tickets_min"]:
            return False, f"fewer than {state['tickets_min']} tickets"
    return True, ""


async def run_scenario(http: httpx2.AsyncClient, path: Path) -> None:
    scenario = yaml.safe_load(path.read_text(encoding="utf-8"))
    name = scenario.get("name", path.stem)
    await http.post(f"{config.STAND_URL}/mock/admin/reset")

    response = await http.post(
        f"{config.BACKEND_URL}/api/session", json={"user": scenario["user"]}
    )
    session_id = response.json()["session_id"]
    record = scenario_report.ScenarioRecord.from_scenario(name, scenario)
    RECORDS.append(record)
    sub = config.USERS[scenario["user"]].sub

    all_events: list[dict] = []
    for turn in scenario["turns"]:
        before = await scenario_report.take_snapshot(http, sub)
        events = await chat_turn(http, session_id, turn["say"])
        all_events.extend(events)
        changes = scenario_report.list_changes(
            before, await scenario_report.take_snapshot(http, sub)
        )
        ok, why = await check_expectations(http, turn, events)
        if ok:
            ok, why = scenario_report.check_unchanged(turn, changes)
        record.add_turn(turn["say"], events, changes, why)
        if not ok:
            RESULTS.append(
                (name, False, f'message "{turn["say"][:40]}": {why}')
            )
            return

    RESULTS.append((name, True, record.join_trace_ids()))


async def main() -> int:
    wanted = sys.argv[1:]
    files = sorted(DIALOGS.glob("*.yaml"))
    async with client() as http:
        for path in files:
            if wanted and not any(
                path.stem.startswith(prefix) for prefix in wanted
            ):
                continue
            try:
                await run_scenario(http, path)
            except Exception as error:  # noqa: BLE001
                import traceback

                traceback.print_exc()
                RESULTS.append((path.stem, False, repr(error)[:160]))
        # Each scenario resets the mocks before it starts, so the last one's
        # changes would stay, and checks that expect the seeded data, such
        # as make e2e, would fail after a run.
        await http.post(f"{config.STAND_URL}/mock/admin/reset")

    print("\n──── scenario matrix ────")
    for name, ok, why in RESULTS:
        print(f"[{'ok ' if ok else 'FAIL'}] {name} {why}")
    failed = [result for result in RESULTS if not result[1]]
    print(f"\ntotal: {len(RESULTS) - len(failed)}/{len(RESULTS)} green")
    scenario_report.print_failures(RECORDS)
    # A partial run would report fewer scenarios than there are.
    if not wanted:
        async with client() as http:
            await scenario_report.write_report(http, RESULTS, RECORDS)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
