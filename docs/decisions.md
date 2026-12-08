# Decisions

The decisions that shape the code, each with its reason, and the system's
known limits. How the parts fit together: [architecture](architecture.md).

## Agents and turns

- The model proposes, code decides. The planner only plans; code gates the
  plan, recognizes answers to a card, executes, and writes every text a
  model could distort: card prices, ticket ids (a small model turned
  `t_1674` into another id), denials, execution replies.
- One planner call per turn, no re-plan after the reports: a re-plan would
  feed the planner tool output, the knowledge base trap included.
- `Plan.reasoning` comes first and `steps` has no default: the model writes
  JSON in field order, and with a default a reply in the model's own shape
  parsed as an empty plan. Schemas are non-strict and `Step` takes field
  aliases, because small models fail strict schemas and rename fields.
- A change is routed by intent, not by name: the planner knows no plan or
  add-on names, the change agent's tools check them. Catalog names in the
  planner prompt were tried and removed: they routed an unknown name away
  from the agent that could refuse it.
- A question the planner can't place gets a `kb` step; no steps only for a
  greeting or thanks. With no steps the editor just greeted.
- `access_mode` is advisory: rights come from the allowlist and the PDP,
  never from the plan.
- A worker agent gets only its task: no history, no other reports.
- Worker prompt forks read the visible tools, not the role; the editor's fork
  reads the role, because who reads the reply is a fact about the person.
- The editor's citations are filtered to the articles found, with one repair
  try when all were lost: prompts alone left a third of such replies
  uncited. Raw tool output never stands in for an empty report.
- A turn runs in its own task, so a client disconnect never leaves an action
  done and unrecorded. A failed turn logs the error type and frames, never
  the exception text, which may quote the model.

## Cards and execution

- One card is one operation with one key, `<action>:<pending_id>`. The key is
  stored only when the account changed: a refusal or a failure leaves it
  free and the card pending, so a later "yes" retries and "operator" can
  escalate with the card's details.
- The billing mock checks the same key in the transaction that changes the
  plan: a second barrier. Its `duplicate` while our key was free means a lost
  response was retried, so it is recorded as `executed`.
- Code classifies answers, no model. A question is never an answer; "no"
  wins over "yes" (a wrong cancel is cheaper than a wrong execution); "yes"
  confirms only when the message holds nothing else.
- Only a live card takes answers. A later "yes" goes to the agents, who can't
  execute anything, and the history tells them how the card ended.
- An unsafe output check blocks the card of its turn: a turn whose text shows
  an injection can't be trusted with the card it made.
- Names match exactly after cleanup only (quotes, case, "the", the kind
  word): a prefix or fuzzy match could change the wrong thing.

## Security

- A token per MCP server (RFC 8707 audience) and the subject from the
  verified token: a tool with no subscriber argument has nothing to swap.
- The backend is a trusted client of a demo issuer; the MCP servers check
  tokens as in production. A new key id on every issuer start lets servers
  pick up the new key without a restart.
- The action server checks no role or scope: the allowlist and the PDP decide
  who may write, its business rules answer every caller. The REST mocks have
  no authentication; the action server is the trust boundary.
- Only `plans:write` changes a role's tools, opening the cards to a client.
  Reads touch only the caller's data or need the operator role, which the CRM
  server checks. The operator changes nothing: a card is always for the
  token's subject.
- A denied tool call ends the run with a fixed text the model never sees, so
  it can't retry the change on another account. Refusal texts name no
  internal service and don't reveal the text check.
- Fail closed for writes, open for reads: reads never ask the PDP (its
  session opens on the first card stage); without the PDP or a guardrail
  verdict no card stage passes.
- Dogwood's history keeps denied requests too, so the PDP keeps a "yes" to an
  unknown card and an Execute of an unconfirmed card away from the policy.
- The PDP stamps its own clock and the card's deadline into the input: a PEP
  can't move a deadline, and live Dogwood events carry no time.
- A PDP decision that can't be journaled is a Deny: an Allow missing from the
  journal would be lost on restore. `details` is sent with sorted keys,
  because jsonb reorders keys and the policy compares the string.
- The plan change limit counts distinct cards (`count_distinct_within`), so
  repeats and retries of one card take one slot. The number two lives in
  rule 4 of `cards.dw`, `PLAN_CHANGE_LIMIT` in the PDP and the text
  `SESSION_PLAN_CHANGE_LIMIT`: change them together. `CARD_TTL_SEC` must be
  the same for `api` and `pdp`. A new chat gets a new limit; the billing
  mock's daily limit is the cap across sessions.
- Every message gets the input check, a "yes" too: the turn that executes
  must know whether the guardrail answers.
- The guardrail asks the model by default, after the rules: rules give exact,
  deterministic categories, the model catches meaning they miss. CI runs
  `GUARDRAIL_MODEL=0`: it has no weights. A model that fails to load stops
  the service, since rules alone would hide a weaker check.
- The model's revision is pinned, and the one policy line that is a rule of
  Russian law, not an attack, is cut from its prompt. Policy lines of our own
  were tried and dropped: the 0.6B model hardly reads them.
- Raw tool output is not checked: an injected instruction can only shape what
  a model writes (the output check) or a card (the PDP and the "yes").

## Data and observability

- Three records: logs (temporary), telemetry (a lost row is acceptable),
  audit (a lost row is a defect). No journal holds message text; DEBUG logs
  do, so DEBUG is for development only.
- A failed audit write is logged with every field and the caller goes on:
  the change already happened and the reply must say so.
- The audit's `what` is the account action a call attempts, so one value
  finds every attempt at a change. Free text (`note`) is never logged.
- The schema is `000_init.sql` plus one file, `001`, extended instead of
  adding `002`. Migrations are idempotent, with no downs.

## LLM

- Failover is per model request, not per run: rerunning a run would call its
  tools again and make a second card or ticket. Each run gets its own
  `FailoverModel`, not a switch of the SDK's process-wide default client.
- Switch only on 429, 5xx, a timeout or a connection error: a 400 or 401
  would fail elsewhere too, and switching would hide a wrong setup. Pool
  clients don't retry, so the pool is the only retry layer; it never waits,
  so it needs no jitter.
- `LLM_TIMEOUT_SEC` is 180 s: a local model on a long prompt needs minutes.
- Each answer is priced at its own provider's price. The secondary's model id
  is pinned, not an alias that could change model and price unnoticed.

## Known limits

- A refused plan change Execute still takes a slot of the session limit: the
  policy's history counts requests, not verdicts. A card counts from its
  first Execute, also when execution then fails.
- The issuer is a demo: no passwords, consent or PKCE.
- One PDP process holds the authorizers, and one `api` process holds the
  sessions in memory: neither scales out, and an `api` restart drops every
  chat. The allowlist is a snapshot of the session's token.
- `within 1h` and `24h` never close live; the session's life is the window.
- The idempotency check and insert are not atomic; the per-session turn lock
  serializes them. Add-ons and contacts have no billing barrier behind it.
- Card states aren't guarded in the database, and `build_card` fails on a
  state `CardState` doesn't know: add a state there before writing it.
- Append-only holds only through the audit module; a failed write exists only
  in the log. A run that raises leaves no `llm_calls` row.
- The rule engine is a lab heuristic. The model misses role-play, and a
  paraphrase of the knowledge base trap passes the output check into the
  planner history; a card it leads to still needs a "yes".
- The guardrail model takes ~230 ms a check on an M4, one check at a time.
- A refused message isn't remembered, so a follow-up has no context. One plan
  per turn: the planner can't act on what an agent found.
- An `McpPool` retry after a real transport fault can create a second ticket.
- Both providers out (primary cooling down, secondary at 429) fails turns
  until a cooldown ends. A hung single provider takes about 9 minutes to fail
  (180 s, two retries). One blended price per model.
- `BUDGET_USD` is read but not applied; `budget_exhausted` and
  `token_refreshed` are never written.
- Without LM Studio's embedding model (or with another model id than
  `EMBED_MODEL`) search falls back to word matching.
- After `make reset`, `make trace` can't find a card's creating turn: the
  reset empties `pending_cards`.
