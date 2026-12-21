-- 001_initial_schema.sql
-- Open Trainer canonical PostgreSQL schema (squashed baseline).

CREATE TABLE IF NOT EXISTS athlete (
    athlete_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    dob DATE NULL,
    sex TEXT NULL,
    height_cm NUMERIC(5,2) NULL,
    home_tz TEXT NOT NULL DEFAULT 'America/Los_Angeles',
    current_tz TEXT NOT NULL DEFAULT 'America/Los_Angeles',
    unit_pref TEXT NOT NULL DEFAULT 'imperial',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS source_connection (
    id BIGSERIAL PRIMARY KEY,
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    source_type TEXT NOT NULL,
    credentials_enc TEXT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    last_success_at TIMESTAMPTZ NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (athlete_id, source_type)
);

CREATE TABLE IF NOT EXISTS sync_run (
    id BIGSERIAL PRIMARY KEY,
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    trigger_type TEXT NOT NULL DEFAULT 'manual',
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ NULL,
    status TEXT NOT NULL DEFAULT 'running',
    cursor TEXT NULL,
    rows_new INTEGER NOT NULL DEFAULT 0,
    rows_updated INTEGER NOT NULL DEFAULT 0,
    rows_rejected INTEGER NOT NULL DEFAULT 0,
    error_message TEXT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_run_athlete_time ON sync_run(athlete_id, started_at DESC);

CREATE TABLE IF NOT EXISTS raw_payload (
    id BIGSERIAL PRIMARY KEY,
    sync_run_id BIGINT REFERENCES sync_run(id) ON DELETE CASCADE,
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raw_payload_expires ON raw_payload(expires_at);

CREATE TABLE IF NOT EXISTS workout (
    id BIGSERIAL PRIMARY KEY,
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    workout_type TEXT NOT NULL,
    start_time TIMESTAMPTZ NOT NULL,
    end_time TIMESTAMPTZ NOT NULL,
    utc_offset_min INTEGER NULL,
    duration_min NUMERIC(8,2) NOT NULL,
    distance_meters NUMERIC(10,2) NULL,
    active_kcal NUMERIC(8,2) NULL,
    avg_heart_rate_bpm NUMERIC(5,1) NULL,
    avg_power_watts NUMERIC(6,1) NULL,
    avg_cadence_spm NUMERIC(5,1) NULL,
    elevation_gain_m NUMERIC(8,2) NULL,
    ground_contact_time_ms NUMERIC(6,1) NULL,
    vertical_oscillation_cm NUMERIC(5,1) NULL,
    stride_length_m NUMERIC(4,2) NULL,
    hr_recovery_1min_bpm NUMERIC(5,1) NULL,
    notes TEXT NULL,
    effort_score_estimated NUMERIC(3,1) NULL,
    effort_score_user NUMERIC(3,1) NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (athlete_id, source, external_id)
);
CREATE INDEX IF NOT EXISTS idx_workout_athlete_start ON workout(athlete_id, start_time DESC);

CREATE TABLE IF NOT EXISTS lift_set (
    id BIGSERIAL PRIMARY KEY,
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    workout_external_id TEXT NULL,
    exercise_id TEXT NOT NULL,
    exercise_title TEXT NOT NULL,
    weight_kg NUMERIC(6,2) NULL,
    reps INTEGER NULL,
    rpe NUMERIC(3,1) NULL,
    set_type TEXT NOT NULL DEFAULT 'normal',
    set_order INTEGER NOT NULL DEFAULT 1,
    performed_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (athlete_id, source, external_id)
);
CREATE INDEX IF NOT EXISTS idx_lift_set_athlete_ex_perf ON lift_set(athlete_id, exercise_id, performed_at DESC);

CREATE TABLE IF NOT EXISTS daily_metrics (
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    date DATE NOT NULL,
    step_count INTEGER NULL,
    active_energy_kcal NUMERIC(8,2) NULL,
    resting_hr_bpm NUMERIC(5,1) NULL,
    hrv_sdnn_ms NUMERIC(6,2) NULL,
    vo2_max NUMERIC(5,2) NULL,
    walking_asymmetry_pct NUMERIC(5,2) NULL,
    wrist_temp_f NUMERIC(5,2) NULL,
    sleeping_resp_rate_bpm NUMERIC(5,2) NULL,
    oxygen_saturation_pct NUMERIC(5,2) NULL,
    walking_hr_bpm NUMERIC(5,1) NULL,
    weight_kg NUMERIC(5,2) NULL,
    sleep_hours NUMERIC(4,2) NULL,
    sleep_deep_hours NUMERIC(4,2) NULL,
    sleep_rem_hours NUMERIC(4,2) NULL,
    sleep_start_time TIMESTAMPTZ NULL,
    sleep_end_time TIMESTAMPTZ NULL,
    sleep_efficiency_pct NUMERIC(5,2) NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (athlete_id, date)
);
CREATE INDEX IF NOT EXISTS idx_daily_metrics_athlete_date ON daily_metrics(athlete_id, date DESC);

CREATE TABLE IF NOT EXISTS injury_signal (
    id TEXT PRIMARY KEY,
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    canonical_region TEXT NOT NULL,
    side TEXT NOT NULL DEFAULT 'bilateral',
    category TEXT NOT NULL DEFAULT 'pain',
    severity TEXT NOT NULL DEFAULT 'mild',
    status TEXT NOT NULL DEFAULT 'active',
    raw_text TEXT NULL,
    exercise_context TEXT NULL,
    first_reported_date DATE NOT NULL,
    last_mentioned_date DATE NOT NULL,
    source TEXT NOT NULL DEFAULT 'intake_form',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_injury_signal_athlete_status ON injury_signal(athlete_id, status);

CREATE TABLE IF NOT EXISTS intake_version (
    id BIGSERIAL PRIMARY KEY,
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    version_num INTEGER NOT NULL DEFAULT 1,
    schema_version TEXT NOT NULL DEFAULT '1.0',
    submitted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    declared_payload JSONB NOT NULL,
    observed_baseline JSONB NOT NULL DEFAULT '{}'::jsonb,
    overrides JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (athlete_id, version_num)
);

CREATE TABLE IF NOT EXISTS program (
    id BIGSERIAL PRIMARY KEY,
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    intake_version_id BIGINT REFERENCES intake_version(id) ON DELETE SET NULL,
    program_version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'draft',
    confidence TEXT NOT NULL DEFAULT 'high',
    start_date DATE NOT NULL,
    total_weeks INTEGER NOT NULL,
    plan_display_title TEXT NOT NULL,
    plan_payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    activated_at TIMESTAMPTZ NULL,
    archived_at TIMESTAMPTZ NULL
);
CREATE INDEX IF NOT EXISTS idx_program_athlete_status ON program(athlete_id, status);

CREATE TABLE IF NOT EXISTS bot_state (
    athlete_id TEXT PRIMARY KEY REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    state JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS health_upload_receipt (
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id),
    batch_id UUID NOT NULL,
    payload_sha256 TEXT NOT NULL,
    generated_at TIMESTAMPTZ NOT NULL,
    completed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    result JSONB NOT NULL,
    PRIMARY KEY (athlete_id, batch_id)
);
CREATE INDEX IF NOT EXISTS health_upload_latest
    ON health_upload_receipt (athlete_id, generated_at DESC);

CREATE TABLE IF NOT EXISTS weekly_training_baseline (
    id BIGSERIAL PRIMARY KEY,
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    label TEXT NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (athlete_id, fingerprint),
    UNIQUE (athlete_id, id)
);

CREATE TABLE IF NOT EXISTS weekly_training_draft (
    id BIGSERIAL PRIMARY KEY,
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    baseline_id BIGINT NOT NULL,
    review_start DATE NOT NULL,
    target_start DATE NOT NULL,
    revision INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft', 'review_required', 'blocked')),
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (athlete_id, baseline_id) REFERENCES weekly_training_baseline(athlete_id, id),
    CHECK (EXTRACT(ISODOW FROM review_start) = 1),
    CHECK (target_start = review_start + 7),
    UNIQUE (athlete_id, target_start, revision),
    UNIQUE (athlete_id, target_start, fingerprint)
);

CREATE TABLE IF NOT EXISTS job_heartbeat (
    id BIGSERIAL PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    job TEXT NOT NULL CHECK (job IN ('checkins', 'ingestion')),
    runner TEXT NOT NULL
        CHECK (runner IN ('pi', 'github', 'github_manual', 'unknown')),
    started_at TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    succeeded BOOLEAN NOT NULL
);
CREATE INDEX IF NOT EXISTS job_heartbeat_lookup
    ON job_heartbeat (athlete_id, job, runner, finished_at DESC);

CREATE TABLE IF NOT EXISTS injury_concern (
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    concern_id TEXT NOT NULL,
    body JSONB NOT NULL,
    phase TEXT GENERATED ALWAYS AS (body->>'phase') STORED,
    region TEXT GENERATED ALWAYS AS (body->>'region') STORED,
    side TEXT GENERATED ALWAYS AS (body->>'side') STORED,
    PRIMARY KEY (athlete_id, concern_id)
);

CREATE TABLE IF NOT EXISTS injury_concern_event (
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position >= 0),
    body JSONB NOT NULL,
    concern_id TEXT GENERATED ALWAYS AS (body->>'concern_id') STORED,
    action TEXT GENERATED ALWAYS AS (body->>'action') STORED,
    at TEXT GENERATED ALWAYS AS (body->>'at') STORED,
    PRIMARY KEY (athlete_id, position)
);

CREATE TABLE IF NOT EXISTS approved_program (
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    slot TEXT NOT NULL CHECK (slot IN ('week', 'history')),
    program_key TEXT NOT NULL,
    body JSONB NOT NULL,
    approval_id TEXT GENERATED ALWAYS AS (body->>'approval_id') STORED,
    status TEXT GENERATED ALWAYS AS (body->>'status') STORED,
    approved_at TEXT GENERATED ALWAYS AS (body->>'approved_at') STORED,
    PRIMARY KEY (athlete_id, slot, program_key)
);

CREATE TABLE IF NOT EXISTS checkin_session (
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    body JSONB NOT NULL,
    kind TEXT GENERATED ALWAYS AS (body->>'kind') STORED,
    local_day TEXT GENERATED ALWAYS AS (body->>'local_day') STORED,
    review_status TEXT GENERATED ALWAYS AS (body->>'review_status') STORED,
    PRIMARY KEY (athlete_id, session_id)
);

CREATE TABLE IF NOT EXISTS bot_state_table_sync (
    athlete_id TEXT NOT NULL REFERENCES athlete(athlete_id) ON DELETE CASCADE,
    domain TEXT NOT NULL CHECK (domain IN ('concerns', 'programs', 'sessions')),
    source_md5 TEXT NOT NULL,
    shape JSONB NOT NULL,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    copy_error TEXT,
    copy_failed_at TIMESTAMPTZ,
    PRIMARY KEY (athlete_id, domain)
);

CREATE TABLE IF NOT EXISTS food_portion (
    id BIGSERIAL PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    name TEXT NOT NULL,
    aliases TEXT[] NOT NULL DEFAULT '{}',
    portion TEXT NOT NULL,
    nutrients JSONB NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('label', 'usda', 'athlete', 'estimate')),
    tolerance NUMERIC NOT NULL CHECK (tolerance > 0 AND tolerance < 1),
    generic BOOLEAN NOT NULL DEFAULT FALSE,
    notes TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    history JSONB NOT NULL DEFAULT '[]'::jsonb,
    UNIQUE (athlete_id, name)
);

CREATE TABLE IF NOT EXISTS food_log (
    id BIGSERIAL PRIMARY KEY,
    athlete_id TEXT NOT NULL,
    local_date DATE NOT NULL,
    discord_message_id TEXT NOT NULL,
    item_index INTEGER NOT NULL CHECK (item_index >= 0),
    words TEXT NOT NULL,
    item TEXT NOT NULL,
    portion_id BIGINT REFERENCES food_portion (id),
    amount NUMERIC NOT NULL CHECK (amount > 0),
    nutrients JSONB NOT NULL,
    tolerance NUMERIC NOT NULL CHECK (tolerance > 0 AND tolerance < 1),
    status TEXT NOT NULL CHECK (status IN ('confirmed', 'estimated')),
    logged_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    history JSONB NOT NULL DEFAULT '[]'::jsonb,
    UNIQUE (athlete_id, discord_message_id, item_index)
);
CREATE INDEX IF NOT EXISTS food_log_by_day ON food_log (athlete_id, local_date);
CREATE INDEX IF NOT EXISTS food_log_by_portion ON food_log (portion_id);
