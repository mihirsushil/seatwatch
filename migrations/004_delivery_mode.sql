ALTER TABLE sections
    ADD COLUMN IF NOT EXISTS online_course BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS delivery_mode TEXT NOT NULL DEFAULT 'in_person'
        CHECK (delivery_mode IN ('in_person', 'online', 'hybrid'));

CREATE INDEX IF NOT EXISTS idx_sections_quarter_delivery_mode
    ON sections (quarter, delivery_mode);
