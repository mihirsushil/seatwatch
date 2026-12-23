CREATE INDEX IF NOT EXISTS idx_sections_ge_codes
    ON sections USING GIN (ge_codes);
