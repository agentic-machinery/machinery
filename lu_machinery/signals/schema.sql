-- Append-only PostgreSQL schema for signal handling action ledger and owner-raised problems (#3112).
-- Lives beside driver_state.journal_entries in the project database.
-- Applied only by the migration owner; service roles receive SELECT and INSERT only.

CREATE SCHEMA IF NOT EXISTS driver_state;

CREATE TABLE IF NOT EXISTS driver_state.signal_action (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id text NOT NULL CHECK (length(trim(case_id)) > 0),
    case_ref text NOT NULL CHECK (case_ref ~ '^SIG-[0-9A-F]{12}$'),
    signal_id text NOT NULL CHECK (signal_id ~ '^[a-z][a-z0-9-]{1,79}$'),
    subject text NOT NULL CHECK (length(trim(subject)) > 0 AND length(subject) <= 256),
    occurrence_id text NOT NULL CHECK (length(trim(occurrence_id)) > 0 AND length(occurrence_id) <= 128),
    event text NOT NULL CHECK (
        event IN (
            'observed',
            'decided',
            'intent',
            'acted',
            'verified',
            'resolved',
            'escalated',
            'notified',
            'acknowledged',
            'accepted',
            'reopened',
            'refused',
            'ambiguous',
            'circuit_tripped',
            'circuit_reset'
        )
    ),
    actor text NOT NULL CHECK (length(trim(actor)) > 0 AND length(actor) <= 128),
    registry_version text NOT NULL CHECK (registry_version ~ '^[0-9a-f]{64}$'),
    reason_code text NOT NULL CHECK (reason_code ~ '^[a-z][a-z0-9_:-]{1,95}$'),
    operation_key text UNIQUE CHECK (operation_key IS NULL OR (length(trim(operation_key)) > 0 AND length(operation_key) <= 256)),
    evidence_ref text CHECK (evidence_ref IS NULL OR length(evidence_ref) <= 512),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    occurred_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS signal_action_case_id_idx
    ON driver_state.signal_action (case_id, id);

CREATE INDEX IF NOT EXISTS signal_action_signal_subject_idx
    ON driver_state.signal_action (signal_id, subject, id DESC);

CREATE INDEX IF NOT EXISTS signal_action_occurred_at_idx
    ON driver_state.signal_action (occurred_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS driver_state.signal_problem_event (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    problem_id text NOT NULL CHECK (length(trim(problem_id)) > 0 AND length(problem_id) <= 64),
    problem_ref text NOT NULL CHECK (problem_ref ~ '^PRB-[0-9A-F]{12}$'),
    event text NOT NULL CHECK (event IN ('opened', 'triaged', 'linked_signal', 'closed', 'reopened')),
    summary text NOT NULL CHECK (length(trim(summary)) > 0 AND length(summary) <= 240),
    owner_lane text NOT NULL CHECK (length(trim(owner_lane)) > 0 AND length(owner_lane) <= 64),
    gap_class text CHECK (gap_class IS NULL OR gap_class IN ('no_signal', 'signal_wrong', 'nobody_acted', 'not_delivered')),
    signal_id text CHECK (signal_id IS NULL OR signal_id ~ '^[a-z][a-z0-9-]{1,79}$'),
    cause_fix_ref text CHECK (cause_fix_ref IS NULL OR length(cause_fix_ref) <= 256),
    replay_test_ref text CHECK (replay_test_ref IS NULL OR length(replay_test_ref) <= 256),
    control_check_ref text CHECK (control_check_ref IS NULL OR length(control_check_ref) <= 256),
    action_ledger_id bigint REFERENCES driver_state.signal_action(id),
    actor text NOT NULL CHECK (length(trim(actor)) > 0 AND length(actor) <= 128),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    occurred_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS signal_problem_event_problem_id_idx
    ON driver_state.signal_problem_event (problem_id, id);

CREATE OR REPLACE FUNCTION driver_state.signal_ledger_forbid_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'driver_state.% is append-only; UPDATE, DELETE, and TRUNCATE are forbidden', TG_TABLE_NAME;
END;
$$;

DROP TRIGGER IF EXISTS signal_action_no_update_delete ON driver_state.signal_action;
CREATE TRIGGER signal_action_no_update_delete
    BEFORE UPDATE OR DELETE ON driver_state.signal_action
    FOR EACH ROW EXECUTE FUNCTION driver_state.signal_ledger_forbid_mutation();

DROP TRIGGER IF EXISTS signal_action_no_truncate ON driver_state.signal_action;
CREATE TRIGGER signal_action_no_truncate
    BEFORE TRUNCATE ON driver_state.signal_action
    FOR EACH STATEMENT EXECUTE FUNCTION driver_state.signal_ledger_forbid_mutation();

DROP TRIGGER IF EXISTS signal_problem_event_no_update_delete ON driver_state.signal_problem_event;
CREATE TRIGGER signal_problem_event_no_update_delete
    BEFORE UPDATE OR DELETE ON driver_state.signal_problem_event
    FOR EACH ROW EXECUTE FUNCTION driver_state.signal_ledger_forbid_mutation();

DROP TRIGGER IF EXISTS signal_problem_event_no_truncate ON driver_state.signal_problem_event;
CREATE TRIGGER signal_problem_event_no_truncate
    BEFORE TRUNCATE ON driver_state.signal_problem_event
    FOR EACH STATEMENT EXECUTE FUNCTION driver_state.signal_ledger_forbid_mutation();

REVOKE ALL ON TABLE driver_state.signal_action FROM PUBLIC;
REVOKE ALL ON TABLE driver_state.signal_problem_event FROM PUBLIC;
