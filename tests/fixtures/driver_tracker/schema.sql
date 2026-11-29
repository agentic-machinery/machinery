-- Synthetic tables for exercising the public CLI. Deployed migrations are
-- tested separately against the deployment's actual roles and constraints.
CREATE SCHEMA driver_state;
CREATE SEQUENCE driver_state.item_number;

CREATE TABLE driver_state.item (
    id text PRIMARY KEY DEFAULT ('C-' || to_char(nextval('driver_state.item_number'), 'FM9999999999999990000')),
    alias text UNIQUE,
    lane text NOT NULL,
    kind text NOT NULL,
    parent_id text REFERENCES driver_state.item(id),
    statement text NOT NULL,
    source_ref text,
    owner text,
    target_utc timestamptz,
    done_when text NOT NULL,
    status text NOT NULL DEFAULT 'open',
    created_utc timestamptz NOT NULL DEFAULT now(),
    updated_utc timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE driver_state.event (
    item_id text NOT NULL REFERENCES driver_state.item(id),
    actor text NOT NULL,
    what text NOT NULL,
    to_value text,
    reason text,
    utc timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE driver_state.evidence (
    item_id text NOT NULL REFERENCES driver_state.item(id),
    claim text NOT NULL,
    command text NOT NULL,
    excerpt text NOT NULL,
    excerpt_sha256 text NOT NULL,
    utc timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE driver_state.link (
    item_id text NOT NULL REFERENCES driver_state.item(id),
    kind text NOT NULL,
    ref text NOT NULL,
    added_utc timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (item_id, kind, ref)
);

CREATE TABLE driver_state.journal_entries (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    project text NOT NULL,
    entry_type text NOT NULL,
    headline text NOT NULL,
    body text NOT NULL,
    links jsonb NOT NULL,
    author_seat text NOT NULL,
    source_key text UNIQUE,
    source_item_id text,
    corrects_id bigint REFERENCES driver_state.journal_entries(id),
    CONSTRAINT journal_corrects_earlier_entry CHECK (
        corrects_id IS NULL OR (entry_type = 'correction' AND corrects_id < id)
    )
);
