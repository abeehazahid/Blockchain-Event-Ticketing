-- Version 4 adds separate short-lived organizer wallet challenges and sessions.
-- Only SHA-256 digests are stored; raw challenge and bearer values stay in memory.
CREATE TABLE organizer_auth_challenges (
    challenge_hash TEXT PRIMARY KEY NOT NULL
        CHECK (length(challenge_hash) = 64 AND challenge_hash NOT GLOB '*[^0-9a-f]*'),
    expires_at INTEGER NOT NULL CHECK (expires_at > 0),
    created_at INTEGER NOT NULL CHECK (created_at > 0)
);

CREATE INDEX idx_organizer_challenges_expiry
    ON organizer_auth_challenges(expires_at);

CREATE TABLE organizer_sessions (
    token_hash TEXT PRIMARY KEY NOT NULL
        CHECK (length(token_hash) = 64 AND token_hash NOT GLOB '*[^0-9a-f]*'),
    wallet_address TEXT NOT NULL
        CHECK (length(wallet_address) = 42 AND substr(wallet_address, 1, 2) = '0x'),
    expires_at INTEGER NOT NULL CHECK (expires_at > 0),
    created_at INTEGER NOT NULL CHECK (created_at > 0)
);

CREATE INDEX idx_organizer_sessions_expiry
    ON organizer_sessions(expires_at);
