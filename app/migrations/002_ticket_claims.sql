-- Version 2 adds one-time claim codes, OTP challenges, and hashed QR tokens.
-- Existing purchase, attendee, event, and ticket values are left untouched.
ALTER TABLE tickets ADD COLUMN claim_code_hash TEXT
    CHECK (claim_code_hash IS NULL OR
        (length(claim_code_hash) = 64 AND claim_code_hash NOT GLOB '*[^0-9a-f]*'));
ALTER TABLE tickets ADD COLUMN qr_token_hash TEXT
    CHECK (qr_token_hash IS NULL OR
        (length(qr_token_hash) = 64 AND qr_token_hash NOT GLOB '*[^0-9a-f]*'));
CREATE UNIQUE INDEX idx_tickets_claim_code_hash ON tickets(claim_code_hash)
    WHERE claim_code_hash IS NOT NULL;
CREATE UNIQUE INDEX idx_tickets_qr_token_hash ON tickets(qr_token_hash)
    WHERE qr_token_hash IS NOT NULL;

CREATE TABLE otp_challenges (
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
