-- SQL command to create the table for flagged events
CREATE TABLE flagged_events (
    id SERIAL PRIMARY KEY,                     -- Auto-incrementing primary key
    rc_id BIGINT NOT NULL,                     -- RecentChanges ID from Wikimedia stream
    event_timestamp TIMESTAMPTZ,               -- Timestamp from the event (with timezone)
    processed_timestamp TIMESTAMPTZ DEFAULT NOW(), -- When the flag was recorded by this script
    item_qid VARCHAR(20),                      -- Wikidata item/property ID (e.g., Q42)
    event_user VARCHAR(255),                   -- User who made the change
    indicator_name VARCHAR(100) NOT NULL,      -- Name of the indicator that triggered (e.g., 'large_removal')
    indicator_details JSONB,                   -- Store the details dict from the indicator as JSONB
    revision_old BIGINT,                       -- Old revision ID (if available)
    revision_new BIGINT,                       -- New revision ID (if available)
    reverted_at TIMESTAMPTZ,                   -- When a revert/undo of revision_new was observed; NULL = still standing
    corrected_at TIMESTAMPTZ,                  -- When a subsequent non-flagging edit on the same slot fixed the content; NULL = not corrected
    edit_lang VARCHAR(40),                     -- Language of a label/description/alias edit; NULL for statements, sitelinks, other edits
    editor_type VARCHAR(20)                    -- 'bot', 'ip', 'temp', 'registered' or 'unknown' (utils.editor_type)
    -- Optional: Add an index for faster querying on rc_id
    -- CREATE INDEX idx_flagged_events_rc_id ON flagged_events(rc_id);
);

-- Index used by the stream-side revert listener to match an Undo on a specific revision.
CREATE INDEX idx_flagged_events_revision_new_active
    ON flagged_events(revision_new)
    WHERE reverted_at IS NULL;

-- Used by mark_corrections / mark_reverts to find an item's open flags; without
-- it nearly every claim or term edit scans the table. On an existing database
-- run it once (CREATE INDEX CONCURRENTLY avoids blocking a running monitor).
CREATE INDEX IF NOT EXISTS idx_flagged_events_item_active
    ON flagged_events(item_qid)
    WHERE reverted_at IS NULL;

COMMENT ON COLUMN flagged_events.rc_id IS 'RecentChanges ID from Wikimedia stream';
COMMENT ON COLUMN flagged_events.event_timestamp IS 'Timestamp from the event (with timezone)';
COMMENT ON COLUMN flagged_events.processed_timestamp IS 'When the flag was recorded by this script';
COMMENT ON COLUMN flagged_events.item_qid IS 'Wikidata item/property ID (e.g., Q42)';
COMMENT ON COLUMN flagged_events.event_user IS 'User who made the change';
COMMENT ON COLUMN flagged_events.indicator_name IS 'Name of the indicator that triggered';
COMMENT ON COLUMN flagged_events.indicator_details IS 'Details dict from the indicator function';
COMMENT ON COLUMN flagged_events.revision_old IS 'Old revision ID (if available)';
COMMENT ON COLUMN flagged_events.revision_new IS 'New revision ID (if available)';
COMMENT ON COLUMN flagged_events.reverted_at IS 'Set when a subsequent stream event undoes revision_new; NULL = not yet reverted';
COMMENT ON COLUMN flagged_events.corrected_at IS 'Set when a subsequent non-flagging edit on the same slot (e.g. (item_qid, lang) for description flags) fixes the content; NULL = not yet corrected';
-- Used by record_flag's replay check (same rc_id + indicator already stored).
-- On an existing database, run this once; without it the check scans the table.
CREATE INDEX IF NOT EXISTS idx_flagged_events_rc_indicator
    ON flagged_events(rc_id, indicator_name);

-- Newest event handled per stream consumer, so main.py can resume with
-- EventStreams `since` after a disconnect or restart (see stream_state.py).
-- main.py also creates this table on first use.
CREATE TABLE IF NOT EXISTS stream_state (
    stream_name   TEXT PRIMARY KEY,
    last_event_dt TIMESTAMPTZ NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Language and editor type of each flag, for report.py's outcome splits.
-- On an existing database run this once (main.py also runs it at startup);
-- rows stored before it have both NULL, and report.py falls back to
-- indicator_details->>'lang' and the user name for them.
ALTER TABLE flagged_events
    ADD COLUMN IF NOT EXISTS edit_lang VARCHAR(40),
    ADD COLUMN IF NOT EXISTS editor_type VARCHAR(20);
COMMENT ON COLUMN flagged_events.edit_lang IS 'Language of a label, description or alias edit (from the edit comment); NULL otherwise';
COMMENT ON COLUMN flagged_events.editor_type IS 'bot, ip, temp, registered or unknown, at the time of the edit';
