CREATE TABLE IF NOT EXISTS homey_observer_current (
    homey_id text NOT NULL,
    device_id text NOT NULL,
    observed_at timestamptz NOT NULL,
    present boolean NOT NULL,
    attributes jsonb NOT NULL,
    capabilities jsonb NOT NULL,
    PRIMARY KEY (homey_id, device_id)
);

CREATE INDEX IF NOT EXISTS homey_observer_current_present_idx
    ON homey_observer_current (homey_id, present, device_id);

CREATE TABLE IF NOT EXISTS homey_observer_history (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    observed_at timestamptz NOT NULL,
    homey_id text NOT NULL,
    device_id text NOT NULL,
    field text NOT NULL,
    old_present boolean NOT NULL,
    old_value jsonb,
    new_present boolean NOT NULL,
    new_value jsonb,
    event_type text NOT NULL CHECK (event_type IN ('initial', 'changed'))
);

CREATE INDEX IF NOT EXISTS homey_observer_history_lookup_idx
    ON homey_observer_history (homey_id, device_id, observed_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS homey_observer_history_retention_idx
    ON homey_observer_history (observed_at);

CREATE TABLE IF NOT EXISTS homey_observer_status (
    singleton_id smallint PRIMARY KEY CHECK (singleton_id = 1),
    state text NOT NULL,
    selected_homey_id text,
    last_success_at timestamptz,
    last_error text,
    updated_at timestamptz NOT NULL
);

ALTER TABLE homey_observer_current
    ADD COLUMN IF NOT EXISTS source_id text;
ALTER TABLE homey_observer_current
    ADD COLUMN IF NOT EXISTS source_sequence bigint;

CREATE TABLE IF NOT EXISTS homey_observer_streams (
    homey_id text PRIMARY KEY,
    source_id text NOT NULL UNIQUE,
    last_sequence bigint NOT NULL DEFAULT 0 CHECK (last_sequence >= 0),
    last_event_at timestamptz,
    last_received_at timestamptz,
    gap_count bigint NOT NULL DEFAULT 0 CHECK (gap_count >= 0),
    last_gap_at timestamptz
);

CREATE TABLE IF NOT EXISTS homey_observer_events (
    event_id uuid PRIMARY KEY,
    source_id text NOT NULL,
    source_sequence bigint NOT NULL CHECK (source_sequence > 0),
    homey_id text NOT NULL,
    event_hash text NOT NULL,
    received_at timestamptz NOT NULL,
    UNIQUE (source_id, source_sequence)
);

CREATE INDEX IF NOT EXISTS homey_observer_events_received_idx
    ON homey_observer_events (received_at);

CREATE TABLE IF NOT EXISTS homey_observer_gaps (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    homey_id text NOT NULL,
    source_id text NOT NULL,
    source_sequence bigint NOT NULL,
    gap_at timestamptz NOT NULL,
    reason text NOT NULL
);

CREATE INDEX IF NOT EXISTS homey_observer_gaps_lookup_idx
    ON homey_observer_gaps (homey_id, gap_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS home_controller_layout (
    singleton_id smallint PRIMARY KEY CHECK (singleton_id = 1),
    layout jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS home_controller_homey_credentials (
    singleton_id smallint PRIMARY KEY CHECK (singleton_id = 1),
    data text NOT NULL
);

CREATE TABLE IF NOT EXISTS home_controller_homey_pending (
    state text PRIMARY KEY,
    browser text NOT NULL,
    auth text NOT NULL,
    expires double precision NOT NULL
);

CREATE TABLE IF NOT EXISTS home_controller_homey_favorites (
    homey text PRIMARY KEY,
    data text NOT NULL
);

REVOKE ALL ON home_controller_homey_credentials, home_controller_homey_pending,
    home_controller_homey_favorites FROM PUBLIC;
