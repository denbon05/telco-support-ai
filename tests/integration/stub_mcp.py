"""A stub MCP pool, and a session and a turn that use it and a stub PEP."""

from api.sessions import Session
from api.turn import permissions
from api.turn.state import Turn
from core import config
from tests.integration.stub_pep import StubPep

# What anna's token allows: the claims the issuer puts in it.
ANNA_ALLOWLIST = permissions.build_allowlist(
    {"role": "client", "scope": "plans:read plans:write charges:read"}
)


class StubMcpPool:
    """Answers like an MCP pool and remembers every call."""

    def __init__(self, result_by_tool: dict[str, dict | Exception]) -> None:
        # What each tool returns. A tool whose result is an exception fails
        # with it, like a server that is down. Calling a tool missing here
        # fails the test with a KeyError.
        self.result_by_tool = result_by_tool
        # Every call in order: the tool's name and its arguments.
        self.tool_calls: list[tuple[str, dict]] = []

    def get_resource_key(self, _tool_name: str) -> str:
        # Every tool these tests call lives on the action server.
        return "actions"

    def get_tool_schema(self, _tool_name: str) -> dict:
        # Only the model reads the schema, and these tests have no model.
        return {"type": "object", "properties": {}}

    def get_tool_description(self, tool_name: str) -> str:
        return tool_name

    async def call(
        self, *, resource_key: str, tool_name: str, args: dict
    ) -> dict:
        del resource_key  # every tool these tests call is on one server
        self.tool_calls.append((tool_name, args))
        tool_result = self.result_by_tool[tool_name]
        if isinstance(tool_result, Exception):
            raise tool_result
        return tool_result


def make_session(mcp_pool: StubMcpPool) -> Session:
    """Return a new session of anna backed by the stub MCP pool.

    Its PEP allows every stage; a test may put another stub in `pep`.
    """
    return Session(
        login="anna-client",
        user=config.USERS["anna-client"],
        # No tokens: the stub MCP pool doesn't check them.
        tokens=None,  # pyright: ignore[reportArgumentType]
        mcp=mcp_pool,  # pyright: ignore[reportArgumentType]
        allowlist=ANNA_ALLOWLIST,
        pep=StubPep(),
    )


def make_turn(mcp_pool: StubMcpPool) -> Turn:
    """Return a turn of a new session of anna backed by the stub MCP pool.

    The turn has a trace of its own, so a test finds the rows it wrote.
    """
    return Turn(make_session(mcp_pool))
