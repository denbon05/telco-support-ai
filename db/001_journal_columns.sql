-- Columns the journals got after the initial schema.
-- The turn that created the card, so its audit entries lead back to it.
alter table pending_cards add column if not exists trace_id text;
-- The turn that asked for a policy decision, so a trace shows the decisions.
alter table policy_events add column if not exists trace_id text;
-- Which provider answered an agent run (primary or secondary) and what the
-- run cost at that provider's price, in USD.
alter table llm_calls add column if not exists provider text;
alter table llm_calls add column if not exists cost_usd numeric(10, 4);
