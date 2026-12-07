# Telco Support Agent

A support chat for a mobile carrier's website, built from several narrow AI
agents. It answers subscribers' questions about their plan, charges and rules
with links to the knowledge base, and changes a plan, add-on or contact only
after the subscriber confirms a card that shows exactly what will change.

[![ci](https://github.com/denbon05/telco-support-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/denbon05/telco-support-ai/actions/workflows/ci.yml)

> **Status:** accepted; being reworked into its final form (a layered
> layout). The stand, the checks, the agents, actions,
> policies and the guardrail run; the end-to-end scenarios pass, and the
> whole contour passed [acceptance](docs/reports/acceptance.md), a switch to
> a second LLM provider included.

## Highlights

- **The model proposes, code decides.** The LLM plans the turn and writes the
  reply. Code validates the plan, a policy service allows each action, and
  code recognizes the subscriber's "yes".
- **Confirmation cards with idempotent execution.** A plan change runs only
  after an explicit confirmation, and a repeated "yes" never runs it twice.
- **A JWT in every call.** MCP servers check the token's audience and read the
  subscriber from it, never from tool arguments. A role allowlist from the
  token hides forbidden tools from the model and checks every call it makes.
- **Policy as code.** Confirmation windows and per-session limits live in
  Dogwood policies evaluated by a separate decision service. If the service is
  unreachable, actions are closed.
- **A guardrail that fails closed for writes.** Text is checked before and after
  the model, by rules and, with `GUARDRAIL_MODEL=1`, by the
  [HiveTraceGuard-Pro](https://huggingface.co/hivetrace/HiveTraceGuard-Pro)
  classifier. If the guardrail is down, reading still works and actions stop.
- **A full audit trail.** Actions, refusals, model calls and tool calls share a
  trace id, so any turn can be reconstructed.
- **LLM provider failover.** With a second provider set, a model request the
  first one fails with 429, 5xx, a timeout or a network error goes to the
  second, and the failed one sits out a cooldown. Every model call records
  which provider answered and what it cost.

## How it works

```mermaid
flowchart LR
    chat[Web chat] --> api[Backend and orchestrator :8000]
    api --> llm[LLM, OpenAI-compatible API]
    api --> guard[Guardrail :8300]
    api --> pdp[Policy decision service :9100]
    api --> actions[Action MCP :8220]
    api --> read[Read-only MCP: crm, billing, kb]
    actions --> mocks[REST mocks: CRM, billing, tickets]
    read --> mocks
    api -. tokens .-> issuer[JWT issuer and JWKS]
    mocks --> db[(PostgreSQL + pgvector)]
```

The stand (port 8100) hosts the web chat, the read-only MCP servers, the REST
mocks of the carrier's systems and the token issuer. Everything else talks to
it the way it would talk to real business systems. Terms are explained in the
[glossary](docs/glossary.md).

## Stack

Python 3.12, OpenAI Agents SDK, MCP over streamable HTTP, FastAPI, PostgreSQL 16
with pgvector, Dogwood policies, PyJWT (RS256), uv, ruff, basedpyright.

## Quick start

Prerequisites: Docker, [uv](https://docs.astral.sh/uv/), and
[LM Studio](https://lmstudio.ai/) (or any OpenAI-compatible endpoint) with a
chat model and the `text-embedding-embeddinggemma-300m-qat` embedding model.

```bash
git clone https://github.com/denbon05/telco-support-ai.git
cd telco-support-ai
make install          # dependencies via uv
cp .env.example .env  # set LLM_BASE_URL, LLM_MODEL, LLM_API_KEY
make infra            # PostgreSQL + pgvector in Docker
make migrate seed     # schema and demo data
make stand            # the stand on :8100; keep it running
```

Optional: the `LLM_SECONDARY_*` values in `.env` add a second provider that
takes over when the first fails. `.env.example` shows the Gemini API free tier.
`LLM_PRICE_USD_PER_1M` and `LLM_SECONDARY_PRICE_USD_PER_1M` are each
provider's price per million tokens: every model call records its cost in USD.

Then start the other processes, each in its own terminal: `make api`,
`make actions`, `make pdp` and `make guardrail` (`GUARDRAIL_MODEL=1 make
guardrail` adds the model; its first start downloads about 1.2 GB of weights).
Or start all five at once with `make up`: a [tmux](https://github.com/tmux/tmux)
session with a pane per process (`make down` stops them and the database).
Open http://127.0.0.1:8100 and pick a demo user:

| User | Role | Can do |
| --- | --- | --- |
| `anna-client` | subscriber | read, and change her plan through a confirmation card |
| `ben-readonly` | subscriber | read only |
| `olivia-operator` | support operator | view subscribers, no changes |

`make reset` restores the demo data at any time.

## Testing

- `make test` runs the unit and the integration tests; CI runs it on every
  pull request and push to `main`. The integration tests need Docker: a
  throwaway Postgres starts for the run. With colima, export
  `TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=/var/run/docker.sock` first.
  `make test-unit` and `make test-integration` run one folder.
- `make e2e` runs the end-to-end tests on the running stack: start it with
  `make up` first. They need no model, and CI doesn't run them.
- `make scenarios` runs end-to-end dialogs from `data/dialogs/` on a live model
  and checks each turn's events and what it changed in the mocks; an attack or
  a refusal must change nothing. A full run writes
  [a report](docs/reports/scenarios.md); `make scenarios S="65 70"` runs only
  the files with these prefixes.
- `make compare-guardrail` runs the guardrail's rules and model on the same
  texts and writes [a report](docs/reports/guardrail-engines.md).
- [The acceptance report](docs/reports/acceptance.md) records a run of the
  whole contour, item by item, with a trace id or a journal row as proof.
- `make lint` and `make format` run ruff and pylint; `make typecheck` runs basedpyright.

## Background

Built as a project of the [Hexlet LLM developer program](https://ru.hexlet.io/programs/llm-developer).
The stand comes from the course starter template. The project passed the
course's automated checks and its mentor review.
