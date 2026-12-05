-- Version 3 stores short-lived, single-use staff wallet challenges and sessions.
-- It contains no private keys, QR tokens, or attendee details.
CREATE TABLE staff_auth_challenges (
    challenge_hash TEXT PRIMARY KEY NOT NULL
        CHECK (length(challenge_hash) = 64 AND challenge_hash NOT GLOB '*[^0-9a-f]*'),
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX idx_staff_challenges_expiry ON staff_auth_challenges(expires_at);

CREATE TABLE staff_sessions (
    token_hash TEXT PRIMARY KEY NOT NULL
        CHECK (length(token_hash) = 64 AND token_hash NOT GLOB '*[^0-9a-f]*'),
    wallet_address TEXT NOT NULL
        CHECK (length(wallet_address) = 42 AND substr(wallet_address, 1, 2) = '0x'),
    expires_at INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX idx_staff_sessions_expiry ON staff_sessions(expires_at);
