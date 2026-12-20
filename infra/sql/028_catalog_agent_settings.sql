-- No rows on rollout. Version zero is the built-in catalogue policy.
CREATE TABLE IF NOT EXISTS catalog_agent_settings (
    version BIGINT PRIMARY KEY CHECK (version > 0),
    settings JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
