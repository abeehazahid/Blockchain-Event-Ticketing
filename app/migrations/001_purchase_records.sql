-- Version 1 adds verified purchase records and permits tickets to exist before
-- an attendee claims them. Existing ticket data is copied without alteration.
ALTER TABLE events ADD COLUMN creation_transaction_hash TEXT
    CHECK (creation_transaction_hash IS NULL OR
        (length(creation_transaction_hash) = 66 AND substr(creation_transaction_hash, 1, 2) = '0x'));

CREATE TABLE purchase_transactions (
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

ALTER TABLE tickets RENAME TO tickets_phase3;

CREATE TABLE tickets (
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

INSERT INTO tickets (
    ticket_id, event_id, purchaser_wallet_address, attendee_name, attendee_email,
    claim_status, check_in_status, contract_checked_at, purchase_transaction_hash,
    purchase_log_index, ticket_source, created_at
)
SELECT
    ticket_id, event_id, purchaser_wallet_address, attendee_name, attendee_email,
    claim_status, check_in_status, contract_checked_at, NULL, NULL, 'legacy', created_at
FROM tickets_phase3;

DROP TABLE tickets_phase3;

CREATE INDEX IF NOT EXISTS idx_events_date ON events(event_date);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_creation_tx
    ON events(creation_transaction_hash) WHERE creation_transaction_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tickets_event ON tickets(event_id);
CREATE INDEX IF NOT EXISTS idx_purchases_event ON purchase_transactions(event_id);
