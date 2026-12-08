"""Unit tests run without services, so nothing here reads or writes a database."""

import pytest

from api.repositories import audit, telemetry
from pdp import service as pdp_service


async def do_nothing(*_args, **_kwargs) -> None:
    """Accept any arguments and do nothing."""


async def read_no_rows(*_args, **_kwargs) -> list[dict]:
    """Accept any arguments and return no rows."""
    return []


@pytest.fixture(autouse=True)
def skip_journal_writes(monkeypatch) -> None:
    """Make the journal writers do nothing and the PDP's journal empty."""
    monkeypatch.setattr(audit, "append", do_nothing)
    monkeypatch.setattr(telemetry, "record_llm_call", do_nothing)
    monkeypatch.setattr(telemetry, "record_tool_call", do_nothing)
    monkeypatch.setattr(pdp_service, "_audit", do_nothing)
    monkeypatch.setattr(pdp_service, "_read_journal", read_no_rows)
