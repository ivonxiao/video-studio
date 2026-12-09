CREATE TABLE IF NOT EXISTS market_versions (
    show_id text NOT NULL,
    market_id text NOT NULL,
    version integer NOT NULL,
    manifest jsonb NOT NULL,
    PRIMARY KEY (show_id, market_id, version)
);

CREATE TABLE IF NOT EXISTS market_heads (
    show_id text NOT NULL,
    market_id text NOT NULL,
    version integer NOT NULL,
    PRIMARY KEY (show_id, market_id),
    FOREIGN KEY (show_id, market_id, version)
        REFERENCES market_versions (show_id, market_id, version)
);

CREATE TABLE IF NOT EXISTS revisions (
    id uuid PRIMARY KEY,
    request jsonb NOT NULL,
    proposal jsonb NOT NULL,
    model_used text NOT NULL,
    state text NOT NULL,
    review jsonb,
    result_version integer
);

CREATE TABLE IF NOT EXISTS production_jobs (
    revision_id uuid NOT NULL REFERENCES revisions (id),
    artifact_id text NOT NULL,
    episode_id text NOT NULL,
    kind text NOT NULL,
    waits_for text[] NOT NULL,
    state text NOT NULL DEFAULT 'queued',
    PRIMARY KEY (revision_id, artifact_id)
);

CREATE TABLE IF NOT EXISTS llm_settings (
    active boolean PRIMARY KEY DEFAULT TRUE CHECK (active),
    version integer NOT NULL,
    protocol text NOT NULL,
    base_url text NOT NULL,
    model text NOT NULL,
    encrypted_key bytea NOT NULL
);

ALTER TABLE llm_settings ADD COLUMN IF NOT EXISTS options jsonb NOT NULL DEFAULT '{}';
