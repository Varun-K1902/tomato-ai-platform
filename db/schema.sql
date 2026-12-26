-- Tomato AI Platform tables. Safe to run many times: everything uses IF NOT EXISTS.
-- Money is stored as whole "nano rupees" (1 rupee = 1,000,000,000) so sums never drift.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS teams (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name              TEXT NOT NULL UNIQUE,
    policy            TEXT NOT NULL DEFAULT 'cheapest' CHECK (policy IN ('cheapest', 'fastest', 'best_quality')),
    budget_nano       BIGINT,              -- per calendar month, NULL means no limit, 0 means nothing allowed
    token_budget      BIGINT,              -- per calendar month, NULL means no limit
    blocked_topics    TEXT[] NOT NULL DEFAULT '{}',
    cache_enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    cache_threshold   REAL NOT NULL DEFAULT 0.90 CHECK (cache_threshold BETWEEN 0 AND 1),
    cache_ttl_seconds INTEGER NOT NULL DEFAULT 3600 CHECK (cache_ttl_seconds > 0),
    source            TEXT NOT NULL DEFAULT 'admin',   -- admin, eval_hook, system or demo
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS api_keys (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id    BIGINT NOT NULL REFERENCES teams(id),
    key_hash   TEXT NOT NULL UNIQUE,       -- SHA-256 of the key. The key itself is never stored.
    prefix     TEXT NOT NULL,              -- first letters, so people can recognise a key
    rpm        INTEGER NOT NULL DEFAULT 60 CHECK (rpm >= 0),
    active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS models (
    name               TEXT PRIMARY KEY,   -- the name teams use
    provider           TEXT NOT NULL,
    upstream_id        TEXT NOT NULL,      -- the name the provider uses
    quality            INTEGER NOT NULL,   -- 0 to 100, used by the best_quality policy
    typical_latency_ms INTEGER NOT NULL,   -- used by "fastest" until we have live measurements
    thinks             BOOLEAN NOT NULL DEFAULT FALSE,  -- spends tokens on hidden reasoning first
    json_schema        BOOLEAN NOT NULL DEFAULT TRUE,   -- provider can enforce a JSON schema itself
    enabled            BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS model_prices (
    model             TEXT NOT NULL REFERENCES models(name),
    starts_on         DATE NOT NULL,       -- prices change, so each price has a start date
    input_usd_per_1m  NUMERIC NOT NULL,
    output_usd_per_1m NUMERIC NOT NULL,
    PRIMARY KEY (model, starts_on)
);

CREATE TABLE IF NOT EXISTS routes (
    name           TEXT PRIMARY KEY,       -- used as the "model" name in a request
    policy         TEXT NOT NULL CHECK (policy IN ('cheapest', 'fastest', 'best_quality')),
    ab_model_a     TEXT REFERENCES models(name),
    ab_model_b     TEXT REFERENCES models(name),
    ab_percent_b   INTEGER NOT NULL DEFAULT 0 CHECK (ab_percent_b BETWEEN 0 AND 100),
    shadow_model   TEXT REFERENCES models(name),
    shadow_percent INTEGER NOT NULL DEFAULT 0 CHECK (shadow_percent BETWEEN 0 AND 100)
);

CREATE TABLE IF NOT EXISTS prompts (
    name        TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS prompt_versions (
    prompt_name TEXT NOT NULL REFERENCES prompts(name),
    version     INTEGER NOT NULL,
    template    TEXT NOT NULL,             -- never edited after it is created
    created_by  TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (prompt_name, version)
);

CREATE TABLE IF NOT EXISTS prompt_labels (
    prompt_name TEXT NOT NULL,
    label       TEXT NOT NULL,             -- "production" is the one the gateway uses
    version     INTEGER NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (prompt_name, label),
    FOREIGN KEY (prompt_name, version) REFERENCES prompt_versions(prompt_name, version)
);

CREATE TABLE IF NOT EXISTS datasets (
    name        TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS dataset_items (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dataset_name TEXT NOT NULL REFERENCES datasets(name),
    variables    JSONB NOT NULL,
    expected     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_runs (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    prompt_name  TEXT NOT NULL REFERENCES prompts(name),
    versions     INTEGER[] NOT NULL,
    models       TEXT[] NOT NULL,
    dataset_name TEXT NOT NULL REFERENCES datasets(name),
    status       TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    created_by   TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at  TIMESTAMPTZ,
    error        TEXT
);

CREATE TABLE IF NOT EXISTS eval_results (
    run_id            BIGINT NOT NULL REFERENCES eval_runs(id),
    item_id           BIGINT NOT NULL REFERENCES dataset_items(id),
    version           INTEGER NOT NULL,
    model             TEXT NOT NULL,
    output            TEXT,
    correct           BOOLEAN NOT NULL,
    latency_ms        INTEGER,
    cost_nano         BIGINT NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    error             TEXT,
    PRIMARY KEY (run_id, item_id, version, model)   -- a restarted run never counts a question twice
);

CREATE TABLE IF NOT EXISTS traces (
    id                TEXT PRIMARY KEY,    -- a trace delivered twice is stored once
    created_at        TIMESTAMPTZ NOT NULL,
    team_id           BIGINT NOT NULL REFERENCES teams(id),
    session_id        TEXT,                -- groups the steps of one agent conversation
    route             TEXT NOT NULL,
    policy            TEXT,
    provider          TEXT,
    model             TEXT,
    status            INTEGER NOT NULL,
    error_code        TEXT,
    stream            BOOLEAN NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    usage_estimated   BOOLEAN NOT NULL,
    cost_nano         BIGINT NOT NULL,
    latency_ms        INTEGER NOT NULL,
    provider_ms       INTEGER NOT NULL,
    overhead_ms       REAL NOT NULL,       -- our own time: latency minus time spent waiting for models
    first_token_ms    INTEGER,
    cache_status      TEXT NOT NULL,       -- hit, semantic_hit, miss or bypass
    cache_similarity  REAL,
    fallback          BOOLEAN NOT NULL,
    attempts          JSONB NOT NULL,
    pii_found         JSONB NOT NULL,
    repaired          BOOLEAN NOT NULL,
    prompt_name       TEXT,
    prompt_version    INTEGER,
    ab_variant        TEXT,
    chaos             TEXT,
    request_text      TEXT NOT NULL,       -- redacted
    response_text     TEXT NOT NULL        -- redacted
);
CREATE INDEX IF NOT EXISTS traces_time ON traces (created_at DESC);
CREATE INDEX IF NOT EXISTS traces_team_time ON traces (team_id, created_at DESC);
CREATE INDEX IF NOT EXISTS traces_session ON traces (session_id) WHERE session_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS usage_daily (
    team_id   BIGINT NOT NULL REFERENCES teams(id),
    day       DATE NOT NULL,               -- Indian date
    requests  BIGINT NOT NULL,
    tokens    BIGINT NOT NULL,
    cost_nano BIGINT NOT NULL,
    PRIMARY KEY (team_id, day)
);

CREATE TABLE IF NOT EXISTS cache_entries (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id    BIGINT NOT NULL REFERENCES teams(id),
    scope_hash TEXT NOT NULL,              -- same model, settings and earlier messages
    question   TEXT NOT NULL,
    embedding  vector(384) NOT NULL,
    response   JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);
-- Keep each embedding inside its row. Postgres would otherwise store it apart, and every comparison would need extra reads.
ALTER TABLE cache_entries ALTER COLUMN embedding SET STORAGE PLAIN;
CREATE INDEX IF NOT EXISTS cache_scope ON cache_entries (team_id, scope_hash);
CREATE INDEX IF NOT EXISTS cache_expiry ON cache_entries (expires_at);

CREATE TABLE IF NOT EXISTS shadow_results (
    trace_id          TEXT PRIMARY KEY,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    route             TEXT NOT NULL,
    primary_model     TEXT NOT NULL,
    candidate_model   TEXT NOT NULL,
    primary_ms        INTEGER NOT NULL,
    candidate_ms      INTEGER,
    primary_cost_nano BIGINT NOT NULL,
    candidate_cost_nano BIGINT,
    agree             BOOLEAN,             -- a judge model says both answers mean the same
    primary_text      TEXT NOT NULL,
    candidate_text    TEXT,
    error             TEXT
);

CREATE TABLE IF NOT EXISTS feedback (
    trace_id   TEXT PRIMARY KEY,
    team_id    BIGINT NOT NULL REFERENCES teams(id),
    score      SMALLINT NOT NULL CHECK (score IN (-1, 1)),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS audit_log (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor      TEXT NOT NULL,
    action     TEXT NOT NULL,
    target     TEXT NOT NULL,
    details    JSONB NOT NULL DEFAULT '{}'
);

-- Mock data for the refund agent. Every chat session gets its own fresh copy of the orders,
-- so two people trying the demo never disturb each other and the dates never get old.
CREATE TABLE IF NOT EXISTS orders (
    session_id   TEXT NOT NULL,
    id           TEXT NOT NULL,
    customer_id  TEXT NOT NULL,
    items        TEXT NOT NULL,
    amount_inr   INTEGER NOT NULL,
    status       TEXT NOT NULL,
    ordered_at   TIMESTAMPTZ NOT NULL,
    late_minutes INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, id)
);

CREATE TABLE IF NOT EXISTS refunds (
    session_id TEXT NOT NULL,
    order_id   TEXT NOT NULL,
    amount_inr INTEGER NOT NULL,
    reason     TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, order_id),    -- one refund per order, enforced by the database
    FOREIGN KEY (session_id, order_id) REFERENCES orders(session_id, id) ON DELETE CASCADE
);
