.PHONY: help install setup test test-unit test-integration lint typecheck \
	format infra infra-stop migrate seed up down mock-carrier api actions \
	pdp guardrail snapshot e2e scenarios compare-guardrail trace reset \
	inspect-mcp

# DEBUG: shows model texts and tool outputs,
# personal data included, so it is for development only.
LOG_LEVEL ?= DEBUG


help:
	@echo "make install    - dependencies (uv sync)"
	@echo "make setup      - dependencies, schema and demo data (the database must be up)"
	@echo "make infra      - Postgres + pgvector (docker compose)"
	@echo "make migrate    - apply db/*.sql"
	@echo "make seed       - demo data and the knowledge base into Postgres"
	@echo "make up         - everything at once: infra and five services in tmux (session telco)"
	@echo "make down       - stop the five services and the containers"
	@echo "make mock-carrier - the mock carrier: issuer, read MCP servers, mocks, web chat (:8100)"
	@echo "make api        - chat backend: agents, cards, SSE (:8000)"
	@echo "make actions    - action MCP server (:8220)"
	@echo "make pdp        - policy decision point with Dogwood policies (:9100)"
	@echo "make guardrail  - guardrail service (:8300)"
	@echo "make snapshot   - rebuild the knowledge base vectors (needs LM Studio)"
	@echo "make test       - unit and integration tests (integration needs Docker)"
	@echo "make test-unit  - unit tests only, no services"
	@echo "make test-integration - tests on a real Postgres (needs Docker)"
	@echo "make e2e        - end-to-end tests on the running stack (make up), no model"
	@echo "make scenarios  - dialog scenarios on a live LLM"
	@echo "                  S=\"65 70\" runs only these; a full run writes docs/reports"
	@echo "make compare-guardrail - guardrail rules and model on the same texts, report in docs/reports"
	@echo "make trace      - journals of one turn, T=<trace_id>; without T, the latest"
	@echo "make reset      - restore the mocks' demo data"
	@echo "make lint       - ruff and pylint (short names), F=<files>"
	@echo "make typecheck  - basedpyright over all the code"
	@echo "make format     - ruff fixes and formatting, F=<files>"
	@echo "make inspect-mcp - all MCP servers in MCP Inspector, LOGIN=<user>"

install:
	uv sync

setup: install migrate seed

test: test-unit test-integration

test-unit:
	uv run pytest tests/unit

# Needs Docker: Testcontainers starts a throwaway Postgres.
test-integration:
	uv run pytest tests/integration

F ?= .
lint:
	uv run ruff check $(F)
	uv run ruff format --check $(F)
	uv run pylint $(F)

typecheck:
	uv run basedpyright api actions core mock_carrier pdp guardrail \
		scripts tests/unit tests/integration tests/e2e

format:
	uv run ruff check --fix-only $(F)
	uv run ruff format $(F)

infra:
	docker compose -p operator-chat-ai up -d

# Stops the containers and keeps them and their data; `make infra` starts them again.
infra-stop:
	docker compose -p operator-chat-ai stop

migrate:
	uv run python -m core.db migrate

seed:
	uv run python -m mock_carrier.seed

# Postgres, then the five services below in one tmux session, a pane each:
# GUARDRAIL_MODEL=0 make up passes the variable on to them.
up: infra
	./scripts/up.sh

# Stops the five services and the containers; the data stays.
down:
	./scripts/down.sh
	$(MAKE) infra-stop

# Each service gets two log levels: LOG_LEVEL for our own lines (structlog,
# core/logging.py), --log-level for uvicorn's; warning hides its line per
# HTTP request.
mock-carrier:
	LOG_LEVEL=$(LOG_LEVEL) uv run uvicorn --factory mock_carrier.app:build_app --host 127.0.0.1 --port 8100 --log-level warning

api:
	LOG_LEVEL=$(LOG_LEVEL) uv run uvicorn api.routes:app --host 127.0.0.1 --port 8000 --log-level warning

actions:
	LOG_LEVEL=$(LOG_LEVEL) uv run uvicorn --factory actions.server:build_app --host 127.0.0.1 --port 8220 --log-level warning

pdp:
	LOG_LEVEL=$(LOG_LEVEL) uv run uvicorn --factory pdp.service:build_app --host 127.0.0.1 --port 9100 --log-level warning

guardrail:
	LOG_LEVEL=$(LOG_LEVEL) uv run uvicorn --factory guardrail.service:build_app --host 127.0.0.1 --port 8300 --log-level warning

snapshot:
	uv run python -m mock_carrier.kb_snapshot

# Needs the stack up (make up); the tests start no service themselves.
e2e:
	uv run pytest tests/e2e

# The scenarios to run, by name prefix: make scenarios S="65 70". Without S,
# all of them, and only then the report is rewritten.
S ?=
scenarios:
	uv run python -m scripts.run_scenarios $(S)

# Downloads the model weights once.
compare-guardrail:
	uv run python -m scripts.compare_guardrail_engines

# The trace to print: make trace T=tr_1a2b3c4d5e6f. Without T, the newest one.
T ?=
trace:
	uv run python -m api.repositories.audit $(T)

reset:
	curl -s -X POST http://127.0.0.1:8100/mock/admin/reset

LOGIN ?= anna-client
INSPECTOR_CATALOG := .mcp-inspector.json

inspect-mcp:
	uv run python -m scripts.write_inspector_catalog $(LOGIN) $(INSPECTOR_CATALOG)
	npx @modelcontextprotocol/inspector@2.13.0 --catalog $(INSPECTOR_CATALOG)
