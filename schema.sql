-- Danfoss drive monitoring - Supabase / PostgreSQL schema.
-- The application applies this file automatically at startup, so manual execution
-- in the Supabase SQL editor is optional. It is kept here for review and for
-- database-first provisioning.

CREATE TABLE IF NOT EXISTS telemetry (
    message_id   TEXT PRIMARY KEY,
    observed_at  TIMESTAMPTZ NOT NULL,
    ingested_at  TIMESTAMPTZ NOT NULL,
    tenant_id    TEXT NOT NULL,
    site_id      TEXT NOT NULL,
    drive_id     TEXT NOT NULL,
    gateway_id   TEXT NOT NULL,
    source       TEXT NOT NULL,
    quality      TEXT NOT NULL DEFAULT 'GOOD',
    edge_status  TEXT NOT NULL DEFAULT 'ok',
    msg_sequence BIGINT,
    run_state    TEXT,
    status_word  INTEGER,
    freq_hz      DOUBLE PRECISION,
    current_a    DOUBLE PRECISION,
    voltage_v    DOUBLE PRECISION,
    power_kw     DOUBLE PRECISION,
    power_factor DOUBLE PRECISION,
    dc_link_v    DOUBLE PRECISION,
    speed_rpm    DOUBLE PRECISION,
    heatsink_c   DOUBLE PRECISION,
    motor_c      DOUBLE PRECISION,
    vib_rms_mm_s DOUBLE PRECISION,
    vib_rms_g    DOUBLE PRECISION,
    vib_crest    DOUBLE PRECISION,
    vib_dom_hz   DOUBLE PRECISION,
    alarm_code   INTEGER,
    warning_code INTEGER,
    extra        JSONB
);

CREATE INDEX IF NOT EXISTS idx_telemetry_drive_time ON telemetry (drive_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_time ON telemetry (observed_at DESC);

CREATE TABLE IF NOT EXISTS events (
    id                   TEXT PRIMARY KEY,
    drive_id             TEXT NOT NULL,
    occurred_at          TIMESTAMPTZ NOT NULL,
    event_type           TEXT NOT NULL,
    severity             TEXT NOT NULL,
    state                TEXT NOT NULL,
    title                TEXT NOT NULL,
    detail               TEXT NOT NULL,
    rule_id              TEXT NOT NULL,
    value_num            DOUBLE PRECISION,
    threshold_num        DOUBLE PRECISION,
    source               TEXT NOT NULL,
    acknowledged_by      TEXT,
    acknowledgement_note TEXT,
    acknowledged_at      TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_events_drive_time ON events (drive_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_state ON events (state, occurred_at DESC);

CREATE TABLE IF NOT EXISTS audit_log (
    id         TEXT PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL,
    actor      TEXT NOT NULL,
    action     TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    detail     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_log (
    id         TEXT PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL,
    channel    TEXT NOT NULL,
    subject    TEXT NOT NULL,
    ok         INTEGER NOT NULL,
    detail     TEXT
);

