-- Latest schema for a brand-new database. Existing Phase 3 databases are
-- upgraded with the versioned migration in migrations/001_purchase_records.sql.
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY NOT NULL
        CHECK (
            length(event_id) > 0
            AND event_id NOT GLOB '*[^0-9]*'
            AND (length(event_id) = 1 OR substr(event_id, 1, 1) <> '0')
        ),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    description TEXT NOT NULL DEFAULT '',
    event_date TEXT NOT NULL CHECK (date(event_date) = event_date),
    location TEXT NOT NULL CHECK (length(trim(location)) > 0),
    creation_transaction_hash TEXT
        CHECK (creation_transaction_hash IS NULL OR
            (length(creation_transaction_hash) = 66 AND substr(creation_transaction_hash, 1, 2) = '0x')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS purchase_transactions (
    transaction_hash TEXT PRIMARY KEY NOT NULL
        CHECK (length(transaction_hash) = 66 AND substr(transaction_hash, 1, 2) = '0x'),
    chain_id INTEGER NOT NULL,
    contract_address TEXT NOT NULL
        CHECK (length(contract_address) = 42 AND substr(contract_address, 1, 2) = '0x'),
    event_id TEXT NOT NULL,
    purchaser_wallet_address TEXT NOT NULL
        CHECK (length(purchaser_wallet_address) = 42 AND substr(purchaser_wallet_address, 1, 2) = '0x'),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    total_paid_wei TEXT NOT NULL CHECK (length(total_paid_wei) > 0 AND total_paid_wei NOT GLOB '*[^0-9]*'),
    block_number INTEGER NOT NULL CHECK (block_number >= 0),
    verified_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (event_id) REFERENCES events(event_id) ON UPDATE CASCADE ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id TEXT PRIMARY KEY NOT NULL
        CHECK (
            length(ticket_id) > 0
            AND ticket_id NOT GLOB '*[^0-9]*'
            AND (length(ticket_id) = 1 OR substr(ticket_id, 1, 1) <> '0')
        ),
    event_id TEXT NOT NULL,
    purchaser_wallet_address TEXT NOT NULL
        CHECK (length(purchaser_wallet_address) = 42 AND substr(purchaser_wallet_address, 1, 2) = '0x'),
    attendee_name TEXT CHECK (attendee_name IS NULL OR length(trim(attendee_name)) > 0),
    attendee_email TEXT CHECK (attendee_email IS NULL OR instr(attendee_email, '@') > 1),
    claim_code_hash TEXT UNIQUE
        CHECK (claim_code_hash IS NULL OR
            (length(claim_code_hash) = 64 AND claim_code_hash NOT GLOB '*[^0-9a-f]*')),
    qr_token_hash TEXT UNIQUE
        CHECK (qr_token_hash IS NULL OR
            (length(qr_token_hash) = 64 AND qr_token_hash NOT GLOB '*[^0-9a-f]*')),
    claim_status TEXT NOT NULL DEFAULT 'unclaimed'
        CHECK (claim_status IN ('unclaimed', 'claimed')),
    check_in_status TEXT NOT NULL DEFAULT 'unknown'
        CHECK (check_in_status IN ('unknown', 'not_checked_in', 'checked_in')),
    contract_checked_at TEXT,
    purchase_transaction_hash TEXT,
    purchase_log_index INTEGER,
    ticket_source TEXT NOT NULL DEFAULT 'legacy'
        CHECK (ticket_source IN ('purchase', 'complimentary', 'legacy')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((attendee_name IS NULL AND attendee_email IS NULL)
        OR (attendee_name IS NOT NULL AND attendee_email IS NOT NULL)),
    CHECK (claim_status <> 'claimed' OR (attendee_name IS NOT NULL AND attendee_email IS NOT NULL)),
    CHECK ((ticket_source = 'purchase'
            AND purchase_transaction_hash IS NOT NULL
            AND purchase_log_index IS NOT NULL)
        OR (ticket_source <> 'purchase'
            AND purchase_transaction_hash IS NULL
            AND purchase_log_index IS NULL)),
    FOREIGN KEY (event_id) REFERENCES events(event_id) ON UPDATE CASCADE ON DELETE RESTRICT,
    FOREIGN KEY (purchase_transaction_hash)
        REFERENCES purchase_transactions(transaction_hash) ON DELETE RESTRICT,
    UNIQUE (purchase_transaction_hash, purchase_log_index)
);

CREATE INDEX IF NOT EXISTS idx_events_date ON events(event_date);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_creation_tx
    ON events(creation_transaction_hash) WHERE creation_transaction_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tickets_event ON tickets(event_id);
CREATE INDEX IF NOT EXISTS idx_purchases_event ON purchase_transactions(event_id);

CREATE TABLE IF NOT EXISTS otp_challenges (
    ticket_id TEXT PRIMARY KEY NOT NULL,
    otp_hash TEXT NOT NULL
        CHECK (length(otp_hash) = 64 AND otp_hash NOT GLOB '*[^0-9a-f]*'),
    attendee_details_hash TEXT NOT NULL
        CHECK (length(attendee_details_hash) = 64 AND attendee_details_hash NOT GLOB '*[^0-9a-f]*'),
    expires_at INTEGER NOT NULL,
    attempts_used INTEGER NOT NULL DEFAULT 0 CHECK (attempts_used >= 0),
    requested_at INTEGER NOT NULL,
    window_started_at INTEGER NOT NULL,
    requests_in_window INTEGER NOT NULL DEFAULT 1 CHECK (requests_in_window > 0),
    FOREIGN KEY (ticket_id) REFERENCES tickets(ticket_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS staff_auth_challenges (
    challenge_hash TEXT PRIMARY KEY NOT NULL
        CHECK (length(challenge_hash) = 64 AND challenge_hash NOT GLOB '*[^0-9a-f]*'),
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS staff_sessions (
    token_hash TEXT PRIMARY KEY NOT NULL
        CHECK (length(token_hash) = 64 AND token_hash NOT GLOB '*[^0-9a-f]*'),
    wallet_address TEXT NOT NULL
        CHECK (length(wallet_address) = 42 AND substr(wallet_address, 1, 2) = '0x'),
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS organizer_auth_challenges (
    challenge_hash TEXT PRIMARY KEY NOT NULL
        CHECK (length(challenge_hash) = 64 AND challenge_hash NOT GLOB '*[^0-9a-f]*'),
    expires_at INTEGER NOT NULL CHECK (expires_at > 0),
    created_at INTEGER NOT NULL CHECK (created_at > 0)
);

CREATE INDEX IF NOT EXISTS idx_organizer_challenges_expiry
    ON organizer_auth_challenges(expires_at);

CREATE TABLE IF NOT EXISTS organizer_sessions (
    token_hash TEXT PRIMARY KEY NOT NULL
        CHECK (length(token_hash) = 64 AND token_hash NOT GLOB '*[^0-9a-f]*'),
    wallet_address TEXT NOT NULL
        CHECK (length(wallet_address) = 42 AND substr(wallet_address, 1, 2) = '0x'),
    expires_at INTEGER NOT NULL CHECK (expires_at > 0),
    created_at INTEGER NOT NULL CHECK (created_at > 0)
);

CREATE INDEX IF NOT EXISTS idx_organizer_sessions_expiry
    ON organizer_sessions(expires_at);
