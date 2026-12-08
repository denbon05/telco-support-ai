-- The schema of the carrier's AI support chat.
-- Applied whole by make migrate when the stand is set up; no down migrations.

create extension if not exists vector;

-- ── Demo users (the JWT subjects) ────────────────────────────────────────
create table if not exists users(
    login   text primary key,
    sub     text unique not null,
    name    text not null,
    role    text not null,
    scopes  text[] not null
);

-- ── The carrier's domain: the state of the CRM, billing and ticket mocks ─
create table if not exists plans(
    name        text primary key,
    price       int not null,
    data_gb     int not null,
    description text not null,
    available   boolean not null default true
);

create table if not exists subscribers(
    sub         text primary key,
    login       text unique not null references users(login),
    name        text not null,
    phone       text not null,
    email       text,
    plan        text not null references plans(name),
    balance     numeric(10,2) not null default 0
);

create table if not exists subscriber_addons(
    sub     text not null references subscribers(sub),
    addon   text not null,
    enabled boolean not null default true,
    price   int not null default 0,
    primary key (sub, addon)
);

create table if not exists billing_events(
    id         bigserial primary key,
    sub        text not null,
    month      text not null,
    label      text not null,
    amount     numeric(10,2) not null,
    created_at timestamptz not null default now()
);

create table if not exists plan_change_log(
    id              bigserial primary key,
    sub             text not null,
    before          text,
    after           text not null,
    idempotency_key text,
    created_at      timestamptz not null default now()
);

create table if not exists tickets(
    id         text primary key,
    sub        text not null,
    subject    text not null,
    note       text not null,
    status     text not null default 'open',
    created_at timestamptz not null default now()
);

-- ── Knowledge base: chunks and vectors (the snapshot is computed ahead) ──
create table if not exists kb_chunks(
    id        bigserial primary key,
    source    text not null,
    title     text not null,
    body      text not null,
    embedding vector(768)
);

-- ── Confirmation cards and idempotency ───────────────────────────────────
create table if not exists pending_cards(
    pending_id text primary key,
    session_id text not null,
    sub        text not null,
    action     text not null,
    details    jsonb not null,
    card       jsonb not null,
    state      text not null default 'pending',
    created_at timestamptz not null default now(),
    expires_at timestamptz not null
);

create table if not exists idempotency(
    key        text primary key,
    sub        text not null,
    action     text not null,
    result     jsonb,
    created_at timestamptz not null default now()
);

-- ── Journals: audit, LLM calls, tool calls, policy decisions ─────────────
create table if not exists audit_log(
    id              bigserial primary key,
    ts              timestamptz not null default now(),
    trace_id        text,
    session_id      text,
    who             text not null,
    what            text not null,
    outcome         text not null,
    args            jsonb,
    before          jsonb,
    after           jsonb,
    idempotency_key text,
    detail          text
);

create table if not exists llm_calls(
    id            bigserial primary key,
    ts            timestamptz not null default now(),
    trace_id      text,
    agent         text,
    model         text,
    input_tokens  int,
    output_tokens int,
    latency_ms    int
);

create table if not exists tool_calls(
    id         bigserial primary key,
    ts         timestamptz not null default now(),
    trace_id   text,
    tool       text not null,
    args       jsonb,
    outcome    text,
    latency_ms int
);

create table if not exists policy_events(
    id         bigserial primary key,
    ts         timestamptz not null default now(),
    session_id text,
    sub        text,
    action     text not null,
    decision   text not null,
    reason     text,
    -- What the policy read, clock stamp included: a restarted PDP replays it.
    -- Null for the PDP's own refusals, which never reach the policy.
    input      jsonb
);
