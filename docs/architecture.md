# Architecture

How the system works now, for an agent that changes it. What the project is
and how to run it: [README](../README.md). Why it is built this way, and its
known limits: [decisions](decisions.md). Terms: [glossary](glossary.md).

## Processes

Five processes on 127.0.0.1 and one Postgres. Ports come from `core/config.py`
(overridable in `.env`); each has a `make` target of the same name.

1. `mock-carrier`, :8100, `mock_carrier/app.py`. The simulated carrier: the
   web chat (`mock_carrier/web/`), the token issuer
   (`mock_carrier/issuer.py`), the read-only MCP servers `crm`, `billing` and
   `kb` at `/<key>/mcp`, and the REST mocks at `/mock/...`
   (`mock_carrier/rest.py` over `mock_carrier/store.py`).
   `mock_carrier/seed.py` (`make seed`, `make reset`) loads `data/demo.yaml`
   and the knowledge base.
2. `api`, :8000, `api/routes.py` (FastAPI). Sessions, turns, agents, cards,
   the SSE stream. The only LLM client and the policy enforcement point (PEP).
3. `actions`, :8220, `actions/server.py`. The action MCP server at
   `/actions/mcp`: three `prepare_*` tools, `execute_action`, `create_ticket`.
   Rules in `actions/service.py`, contracts in `actions/contracts.py`. It
   changes data only through the REST mocks.
4. `pdp`, :9100, `pdp/service.py`. The policy decision point: a Dogwood
   authorizer per chat session over `pdp/policies/cards.dw` and
   `schema.cedarschema`.
5. `guardrail`, :8300, `guardrail/service.py`. `POST /check` flags attacks:
   rules, then the HiveTraceGuard-Pro model (`guardrail/classifier.py`) unless
   `GUARDRAIL_MODEL=0`. Its only state is an outage switch (`/admin/down`,
   `/admin/up`).

Postgres 16 with pgvector runs in Docker (`docker-compose.yml`, port 5434);
`make migrate` applies `db/*.sql` in order.

`core/` serves every process and imports none: `config.py` (settings, demo
users), `db.py` (one async pool per process), `logging.py` (structlog, trace
ids), `server_auth.py` (token checks for MCP servers). Processes never import
each other, with one exception: `api` imports `actions.contracts` for the
action server's error codes, `ActionKind`, `Outcome`, the result types and
their `parse_*` functions. `scripts/` and `tests/` may import anything.

## Layers of `api/`

1. `routes.py`: the HTTP endpoints, SSE framing, and the lifespan (model,
   provider pool, database pool, idle sweep).
2. `sessions.py`: `Session` and the in-memory registry `SESSIONS`: open,
   close, the idle sweep.
3. `turn/`: one turn's flow. `run.py` (the turn), `card_answers.py` (answers
   to a card, execution, escalation, `decide_card`), `results.py` (what the
   agents created and the replies about it), `journal.py` (`start_turn`, the
   guardrail checks, card and check audit entries, the idempotency key),
   `state.py` (`Turn`), and three leaf modules: `answers.py` (the yes/no
   classifier), `permissions.py` (allowlist and call check), `messages.py`
   (every fixed text the subscriber sees).
4. `agents/`: `llm.py` (the single LLM boundary: `setup_model`,
   `build_agent`, `run_agent`), `planner.py` (`Plan`, the gate
   `restrict_plan`), `workers.py` (`AGENT_SPECS`, prompts, `choose_prompt`),
   `editor.py`, `wrap.py` (agent tools over MCP tools), `tools.py`
   (`ToolName`).
5. `adapters/`: clients of other processes. `mcp_client.py` (`McpPool`),
   `tokens.py` (`Tokens`), `pep.py` (`Pep`), `guardrail_client.py`,
   `llm_pool.py` (`ProviderPool`, `FailoverModel`).
6. `repositories/`: Postgres tables. `cards.py`, `idempotency.py`,
   `audit.py` (also the `make trace` printer), `telemetry.py`.

Imports go down: `routes` → `sessions`, `turn` → `agents` → `adapters` →
`repositories` → `core`. The known crossings:

- `agents` import the leaf modules of `turn` (`state`, `permissions`,
  `messages`), never `run`, `card_answers`, `results` or `journal`;
- `adapters/pep.py` imports `repositories.cards.Card` and
  `turn.permissions.Decision`; `turn/permissions.py` imports
  `agents/tools.py`;
- `turn/state.py` imports `DroppedStep` only under `TYPE_CHECKING`, and a
  session builds its planner on the first turn, not on open: both avoid an
  import cycle.

## A turn

1. `routes.chat` finds the session (`sessions.get`); an unknown one gets an
   `error` and a `done` event. Otherwise `session.mark_active()` and
   `stream_turn`, which runs `drive_turn` as its own task (kept in
   `RUNNING_TURNS`) and streams its events from a queue until `done`.
2. `drive_turn` calls `run.run_turn(session, message, emit)`. Any exception
   becomes an `error` event with `messages.TURN_FAILED` and a `turn_failed`
   log line. `done` always ends the stream and carries the trace id.
3. `run_turn` holds `session.turn_lock` for the whole turn.
   `journal.start_turn` creates the `Turn` (a new trace id) and binds
   `trace_id` and `session_id` to the log context.
4. `journal.is_input_safe` checks the message, a typed "yes" too, and sets
   `turn.guard_ok` to whether the guardrail answered. Unsafe: reply
   `INPUT_REFUSED`, the message is not remembered, the turn ends.
5. `cards.find_latest_card` reads the session's newest card;
   `card_answers.apply_message_to_card` classifies the message
   (`answers.classify_card_answer`) and applies it to a live card. If it was
   an answer: a `card_answered` event, code's reply, no agent runs.
6. `run_agents` → `make_plan`: `planner.propose_plan` over the session's
   `planner_messages`, then `restrict_plan` (the gate). A clarifying question
   is the whole reply, after the output check. Kept steps go out as a `plan`
   event.
7. `run_steps` builds the agents the plan names (`build_worker_agents`: tools
   from `wrap.build_agent_tools`, prompt from `choose_prompt`, and
   `stop_run_at_denial`) and runs the steps one after another with
   `llm.run_agent`. An agent gets only its step's `task`.
8. A model's tool call goes through `wrap.call_mcp_tool`: parse the
   arguments, `permissions.admit`, `McpPool.call`, check the action server's
   answer against its contract. A prepared action becomes a card
   (`create_card`: PEP `prepare`, then `cards.store_card`); a ticket gets an
   `escalated` audit entry. Every call leaves a `tool_calls` row.
9. After the agents: `find_new_card` (the newest card changed while they
   ran), ticket ids, and reports of runs stopped at a denial. If there is any,
   `results.send_code_and_editor_replies`: the editor writes over the other
   runs only, the card is read again, one output check covers the editor's
   reply and the card's rows, then the editor's reply, the ticket texts, the
   denial reports, and the card with `CARD_READY` (or `CARD_EXPIRED` if it
   expired during the turn). Otherwise `results.write_reply` (the editor,
   unknown citations removed, one repair if all were lost), the output check,
   and the reply.
10. `send_reply` emits the reply, then `session.remember_turn` adds the
    message and the reply to the planner history (last 20 messages).

SSE events, each `data: {json}`: `plan` (`agents`), `card` (`pending_id`,
`card`), `card_answered` (`pending_id`), `reply` (`text`, `sources`),
`error` (`detail`), `done` (`trace_id`).

## A confirmation card

A card is a prepared action in `pending_cards`: `details` (what execution
gets), `card` (the rows the subscriber reads), `state`, `expires_at`
(`CARD_TTL_SEC`, 120 s). States (`CardState`): `pending`, `confirmed` (the
account has the change), `rejected` ("no", or handed to an operator),
`replaced` (a newer card of the session), `expired`, `blocked` (the output
check found unsafe text in its turn). A card is live while `pending` with
seconds left, counted by the database. A session has at most one pending
card: `store_card` replaces the previous one.

1. Prepare. The change agent calls a `prepare_*` tool; the action server
   normalizes the names, checks the business rules and returns
   `{ok, action, details, view}` or an `ActionError` (MCP error -32002 with
   `retryable` and hints such as `available`). On success `create_card` asks
   the PEP (`Pep.prepare`); only an Allow stores the card.
2. Answer. `classify_card_answer` reads a typed message as yes, no,
   operator or topic; a topic goes to the agents and the card stays live. A
   button press (`decide_card`) is yes or no, under the same lock and through
   the same `apply_card_answer`, checked by the input guardrail as the word.
   A card that is not live takes no answers: a typed message goes to the
   agents, a button gets 404.
3. Confirm and execute (`confirm_and_execute`). `Pep.confirm`, then
   `Pep.execute`. Then `execute_confirmed_card`: the key
   `build_idempotency_key(card)` = `<action>:<pending_id>`;
   `idempotency.execute` calls `execute_action` only if the key has no stored
   result, and stores the result only when the account changed. The reply is
   built by code from the outcome (`messages.build_execution_reply`).
4. Endings. A change: `confirmed`, audit `executed` with `before` and
   `after`. A repeat with a taken key: `duplicate_suppressed`. A refusal at
   execution (`daily_limit`, `same_plan`, ...), a failed call or a policy
   refusal: the card stays `pending` with an audit entry, so a later "yes"
   retries with the same key or "operator" escalates it. The PDP's
   `confirmation_expired`: the card is settled `expired`. "No": `rejected`.
   "Operator": `escalate_card` creates a ticket whose note lists the card's
   rows and its execution attempts from the audit; the card becomes
   `rejected` only once the ticket exists.

`POST /api/cards/{pending_id}/decision` answers `{text, outcome}`, where
`outcome` is the card's state after the answer, or 404 `not_found`.

## Security layers

In the order a request meets them:

1. Tokens. A session holds one JWT (RS256) per MCP server, its `aud` the
   server's resource URI (`RESOURCE_URI_BY_KEY`). Each MCP server, built with
   `make_mcp_server`, checks the signature against the JWKS, `iss`, `aud` and
   `exp` (`JwtVerifier`), else answers 401 with a `resource_metadata` link
   (`build_root_metadata_routes` serves it). `McpPool.call` gets a new token,
   reconnects and retries once after a transport failure or a 401, never
   after a server's own refusal (-32003 role, -32002 action).
2. The subject. Every tool reads the subscriber from the verified token
   (`get_access_token().subject`, `read_token_subject`); no tool takes it as
   an argument. `get_subscriber_overview` is the one tool that takes an id,
   and the CRM server allows it to the operator role only.
3. The allowlist (`turn/permissions.py`). `build_allowlist(claims)` turns the
   token's role and scope into tool names; only `plans:write` opens the
   `prepare_*` tools, to a client. The tool filter: `build_agent_tools` gives
   a model only allowed tools. The call check: `admit` refuses a tool outside
   the allowlist and any top-level argument in `IDENTITY_ARGS`. A denied call
   never reaches a server, writes an audit `denied`, and
   `stop_run_at_denial` ends the run with a fixed text the model never sees.
   `execute_action` is in no group: only code calls it.
4. The gate. `restrict_plan` drops unknown agents, duplicates and steps past
   four, and keeps write access only for `change` and `tickets`.
5. The PDP. The PEP asks it before each card stage (`/authorize` for
   `Prepare` and `Execute`, `/confirm` for `ConfirmCard`) with the card's
   action, id, sorted `details`, the turn's `guard_ok` and the token's `sub`,
   `role` and `scopes`. Rules in `cards.dw`: Prepare only for a client with
   `plans:write`, no identity keys, `guard_ok`; ConfirmCard only for the same
   card prepared earlier, before its deadline; Execute only for the same card
   confirmed, before its deadline; at most two distinct plan change cards per
   session. The PDP stamps its own clock (`now`) into every request and the
   deadline into a Prepare. Before the policy it refuses a "yes" to a card it
   never allowed (`card_not_prepared`) and an Execute of a card it never
   allowed a "yes" to (`confirmation_missing`). Fail closed: no answer, a
   timeout (3 s) or a bad answer is a Deny `pdp_unavailable` in the PEP; a
   decision the PDP can't journal is a Deny `journal_unavailable`. Reads never
   ask the PDP.
6. The guardrail. Input: every message, a "yes" and a button press included.
   Output: the planner's question, the editor's reply and a live card's rows,
   once per turn; code's fixed texts are not checked. Unsafe input ends the
   turn; unsafe output replaces the reply with `OUTPUT_REFUSED` and blocks the
   card. No answer (timeout 2 s, 503, model failure): the text counts as
   safe, `turn.guard_ok` becomes false, and the policy refuses every card
   stage in that turn (`guard_not_ok`).
7. The card: nothing changes without a "yes" that code recognized. Behind
   it, the billing mock keeps its own idempotency record and a daily limit of
   three plan changes (`DAILY_PLAN_CHANGE_LIMIT`).

## Sessions

- Open: `sessions.open_session` gets tokens, connects an `McpPool` to `crm`,
  `billing`, `kb` and `actions`, builds the allowlist and a `Pep`. An unknown
  login gets 422.
- `Session` keeps the user, tokens, connections, allowlist, PEP, planner,
  planner history, `turn_lock` and `last_active_at`. What one turn changes
  (`trace_id`, `guard_ok`, `used_tools`, `dropped_steps`) lives on its
  `Turn`; cards live in Postgres. The turn lock allows one turn or card press
  at a time, so two "yes" can't both pass the idempotency check.
- Close: `DELETE /api/session/{id}` (the web chat sends it on `pagehide` and
  on a user switch) or the idle sweep (every 60 s, after `SESSION_IDLE_SEC`,
  skipping a running turn). The session leaves `SESSIONS` first; `close`
  waits for its turn, closes the connections and asks the PDP to drop it.
- The PDP keeps per session the subject, the authorizer and its history, the
  cards it allowed with their deadlines, the cards it allowed a "yes" to, and
  the plan change cards that reached Execute. The PEP opens the PDP session
  on the first card stage. After a PDP restart a request gets 404, and the
  PEP opens the session again and repeats the request once. Opening a session
  the PDP doesn't hold replays its `policy_events` inputs, clock stamps
  included, into a new authorizer, so cards, confirmations and the limit come
  back. A session id is never rebound to another subject (409).

## Data

Who writes each table:

1. The mock carrier's seed (`make seed`, `make reset`): `users`, `plans`,
   `subscribers`, `subscriber_addons`, `billing_events`, `kb_chunks`. A reset
   also empties `tickets`, `plan_change_log`, `idempotency` and
   `pending_cards`, and keeps the four journals.
2. The REST mocks (`mock_carrier/store.py`): `subscribers` (plan, contacts),
   `subscriber_addons`, `plan_change_log`, `tickets`, and `idempotency` (the
   billing mock stores the key in the transaction that changes the plan).
3. `api`: `pending_cards`, `idempotency`, `audit_log` (append-only, through
   `repositories/audit.py` only), `llm_calls` and `tool_calls`
   (`repositories/telemetry.py`).
4. `pdp`: `policy_events`, with the exact input the policy read.

The trace id (`tr_` + 12 hex) is made by `start_turn` for every message and
card press and bound to the log context. It reaches `audit_log`,
`llm_calls` (`run_agent` reads it from the log context), `tool_calls`,
`policy_events` (the PEP sends it) and `pending_cards.trace_id` (the turn
that created the card); the `done` event returns it. `make trace T=<id>`
prints the four journals of a turn in time order (the newest turn without
`T`), plus, for a card, the turn that created it and every turn that
answered it, found by the idempotency key.

## LLM

- Any OpenAI-compatible endpoint (`LLM_BASE_URL`, `LLM_MODEL`), locally LM
  Studio. `setup_model` sets the Agents SDK's default client: chat
  completions, tracing off, `max_retries=2`, a 180 s timeout.
- Every agent runs through `llm.run_agent`: at most `MAX_AGENT_TURNS` (6)
  model calls, one `llm_calls` row (model, provider, tokens, cost in USD,
  latency) and an `llm_run_completed` line per run.
- Failover: with `LLM_SECONDARY_BASE_URL` set, each run gets a
  `FailoverModel` over the cached `ProviderPool`. Each model request goes to
  the first provider not cooling down; 429, 5xx, a timeout or a connection
  error put it out for `LLM_FAILOVER_COOLDOWN_SEC` and move the request on,
  any other error is raised. With none left, `NoProviderAvailableError` fails
  the turn.
- Reasoning: Gemma without a reasoning parser writes its thoughts between
  `<|channel>` and `<channel|>`; `run_agent` removes those blocks from every
  text output (`remove_thoughts`), so they reach no other agent and no
  subscriber.
- Embeddings: the knowledge base vectors are precomputed (`make snapshot`);
  `search_kb` embeds the query through LM Studio, or matches words when no
  embedding model answers.

## Tests

1. `tests/unit` (`make test-unit`): no services, no database; `conftest.py`
   stubs the journal writers. The policy runs on the real Dogwood authorizer;
   the PDP and the guardrail answer through `httpx2.MockTransport`; the
   provider pool gets stub models and a fake clock; the guardrail uses a stub
   classifier, never the real model.
2. `tests/integration` (`make test-integration`): a throwaway Postgres from
   Testcontainers (needs Docker), tables emptied before each test;
   `StubMcpPool`, `StubPep` and a stub guardrail stand in for the other
   processes. Card answers, idempotency, audit and trace, tool call records,
   word search, the PDP's restore.
3. `tests/e2e` (`make e2e`): the running stack (`make up`), no model; the run
   stops if a service is down. Cards are prepared with the app's own code
   (`prepare_card_like_the_app`), since only agents create them. Tokens, the
   mock carrier, the action server, sessions, the PDP's reasons, the card
   path, a guardrail outage.
4. `make scenarios`: the dialogs of `data/dialogs/` on a live model; each
   turn's events and mock changes are checked, and attacks and refusals must
   change nothing. A full run rewrites `docs/reports/scenarios.md`.

`make test` runs unit and integration; CI runs lint, typecheck and
`make test` with `GUARDRAIL_MODEL=0`. `make e2e` and `make scenarios` are
local only.
