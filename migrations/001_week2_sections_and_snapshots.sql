CREATE TABLE IF NOT EXISTS sections (
    quarter TEXT NOT NULL,
    enroll_code TEXT NOT NULL,
    course_id TEXT NOT NULL,
    dept TEXT NOT NULL,
    course_number TEXT NOT NULL,
    course_num_int INTEGER,
    level TEXT NOT NULL CHECK (level IN ('lower', 'upper', 'grad')),
    title TEXT NOT NULL,
    description TEXT,
    section_code TEXT NOT NULL,
    instruction_type TEXT,
    days TEXT NOT NULL DEFAULT '',
    begin_time TIME,
    end_time TIME,
    times TEXT NOT NULL DEFAULT 'TBA',
    instructor TEXT NOT NULL DEFAULT 'TBA',
    instructors JSONB NOT NULL DEFAULT '[]'::jsonb,
    time_locations JSONB NOT NULL DEFAULT '[]'::jsonb,
    ge_codes TEXT[] NOT NULL DEFAULT '{}',
    units NUMERIC(4, 1),
    max_enroll INTEGER,
    class_closed BOOLEAN NOT NULL DEFAULT FALSE,
    course_cancelled BOOLEAN NOT NULL DEFAULT FALSE,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (quarter, enroll_code)
);

CREATE INDEX IF NOT EXISTS idx_sections_quarter_dept_level
    ON sections (quarter, dept, level);

CREATE INDEX IF NOT EXISTS idx_sections_quarter_begin_time
    ON sections (quarter, begin_time);

CREATE TABLE IF NOT EXISTS space_snapshots (
    id BIGSERIAL PRIMARY KEY,
    quarter TEXT NOT NULL,
    enroll_code TEXT NOT NULL,
    enrolled_total INTEGER,
    max_enroll INTEGER,
    open_seats INTEGER NOT NULL DEFAULT 0,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_space_snapshots_lookup
    ON space_snapshots (quarter, enroll_code, fetched_at DESC, id DESC);
