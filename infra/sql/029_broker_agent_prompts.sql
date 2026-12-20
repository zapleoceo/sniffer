-- The built-in Sniffer prompt is version 0. Keep all subsequent owner revisions.
CREATE TABLE IF NOT EXISTS broker_agent_prompts (
    version BIGINT PRIMARY KEY CHECK (version > 0),
    prompt TEXT NOT NULL CHECK (char_length(prompt) BETWEEN 1 AND 20000),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
