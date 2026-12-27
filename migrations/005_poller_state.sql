CREATE TABLE IF NOT EXISTS poller_state (
    quarter TEXT NOT NULL,
    enroll_code TEXT NOT NULL,
    enrolled_total INTEGER,
    max_enroll INTEGER,
    open_seats INTEGER NOT NULL DEFAULT 0,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (quarter, enroll_code)
);

INSERT INTO poller_state (
    quarter, enroll_code, enrolled_total, max_enroll, open_seats, checked_at
)
SELECT DISTINCT ON (quarter, enroll_code)
    quarter, enroll_code, enrolled_total, max_enroll, open_seats, fetched_at
FROM space_snapshots
ORDER BY quarter, enroll_code, fetched_at DESC, id DESC
ON CONFLICT (quarter, enroll_code) DO NOTHING;
