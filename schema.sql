-- Review lead: Nafi. See TEAM.md for work areas and AI assistance.
-- SQLite database structure used by the Python application.
-- A PRIMARY KEY identifies one row. A FOREIGN KEY links it to another table.
-- UNIQUE prevents duplicates. CHECK rejects values outside the stated rules.
-- CREATE IF NOT EXISTS allows this file to run at every application startup.

-- Accounts store password hashes. NOCASE treats Seller and seller as one name.
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
    password_hash TEXT NOT NULL,
    bio TEXT NOT NULL DEFAULT '' CHECK (length(bio) <= 500),
    email TEXT COLLATE NOCASE,
    -- Legacy metadata only; account access no longer depends on this value.
    email_verified INTEGER NOT NULL DEFAULT 0,
    is_admin INTEGER NOT NULL DEFAULT 0,
    is_suspended INTEGER NOT NULL DEFAULT 0,
    session_version INTEGER NOT NULL DEFAULT 0
);

-- A sale stores an asking price. A free loan has a NULL price.
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
    description TEXT NOT NULL CHECK (length(description) <= 240),
    condition TEXT NOT NULL CHECK (condition IN ('New', 'Used')),
    listing_type TEXT NOT NULL CHECK (listing_type IN ('sale', 'loan')),
    price_pence INTEGER,
    status TEXT NOT NULL DEFAULT 'available',
    owner_id INTEGER REFERENCES users(id),
    borrower_id INTEGER REFERENCES users(id),
    lending_conditions TEXT NOT NULL DEFAULT '' CHECK (length(lending_conditions) <= 1000),
    is_archived INTEGER NOT NULL DEFAULT 0 CHECK (is_archived IN (0, 1)),
    revision INTEGER NOT NULL DEFAULT 0,
    is_removed INTEGER NOT NULL DEFAULT 0,
    moderation_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    CHECK (
        (
            listing_type = 'sale'
            AND price_pence IS NOT NULL
            AND price_pence BETWEEN 1 AND 100000000
            AND status IN ('available', 'sold')
        )
        OR (
            listing_type = 'loan'
            AND price_pence IS NULL
            AND status IN ('available', 'borrowed')
        )
    )
);

-- Keep photos in SQLite so the listing and its images save together.
CREATE TABLE IF NOT EXISTS listing_photos (
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK (position BETWEEN 1 AND 10),
    jpeg BLOB NOT NULL,
    PRIMARY KEY (item_id, position)
);

-- Each initial offer and counteroffer has its own row for the history.
CREATE TABLE IF NOT EXISTS offers (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items(id),
    buyer_id INTEGER NOT NULL REFERENCES users(id),
    proposed_by INTEGER NOT NULL REFERENCES users(id),
    price_pence INTEGER NOT NULL CHECK (price_pence BETWEEN 1 AND 100000000),
    note TEXT NOT NULL CHECK (length(note) <= 300),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'countered', 'accepted', 'declined', 'closed')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS offer_history
    ON offers (item_id, buyer_id, id);

-- One pending offer per conversation and one accepted offer per item.
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_offer_per_buyer
    ON offers (item_id, buyer_id) WHERE status = 'pending';

CREATE UNIQUE INDEX IF NOT EXISTS one_accepted_offer_per_item
    ON offers (item_id) WHERE status = 'accepted';

-- A borrower and lender share one conversation for each item.
CREATE TABLE IF NOT EXISTS message_threads (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    member_id INTEGER NOT NULL REFERENCES users(id),
    UNIQUE (item_id, member_id)
);

-- Messages stay attached to the conversation after an item has been returned.
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    thread_id INTEGER NOT NULL REFERENCES message_threads(id) ON DELETE CASCADE,
    sender_id INTEGER NOT NULL REFERENCES users(id),
    body TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 1500),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS messages_in_order ON messages (thread_id, id);

-- Keep a snapshot so later edits or a returned loan cannot erase activity.
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items(id),
    owner_id INTEGER NOT NULL REFERENCES users(id),
    member_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL CHECK (kind IN ('sale', 'loan')),
    price_pence INTEGER,
    offer_id INTEGER UNIQUE REFERENCES offers(id),
    item_name TEXT NOT NULL,
    lending_conditions TEXT NOT NULL DEFAULT '',
    item_revision INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'active', 'completed', 'declined', 'cancelled')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    confirmed_at TEXT,
    completed_at TEXT,
    return_requested INTEGER NOT NULL DEFAULT 0,
    member_confirmed INTEGER NOT NULL DEFAULT 0,
    CHECK (owner_id <> member_id),
    CHECK (
        (kind = 'sale' AND price_pence IS NOT NULL AND price_pence BETWEEN 1 AND 100000000)
        OR (kind = 'loan' AND price_pence IS NULL)
    )
);

CREATE UNIQUE INDEX IF NOT EXISTS one_pending_transaction_per_member
    ON transactions (item_id, member_id, kind) WHERE state = 'pending';
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_purchase
    ON transactions (item_id) WHERE kind = 'sale' AND state = 'pending';
CREATE UNIQUE INDEX IF NOT EXISTS one_active_loan
    ON transactions (item_id) WHERE kind = 'loan' AND state = 'active';
CREATE UNIQUE INDEX IF NOT EXISTS one_completed_sale
    ON transactions (item_id) WHERE kind = 'sale' AND state = 'completed';

-- The server derives the recipient from a completed transaction.
CREATE TABLE IF NOT EXISTS ratings (
    id INTEGER PRIMARY KEY,
    transaction_id INTEGER NOT NULL REFERENCES transactions(id),
    reviewer_id INTEGER NOT NULL REFERENCES users(id),
    reviewee_id INTEGER NOT NULL REFERENCES users(id),
    stars INTEGER NOT NULL CHECK (stars BETWEEN 1 AND 5),
    comment TEXT NOT NULL DEFAULT '' CHECK (length(comment) <= 500),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (transaction_id, reviewer_id),
    CHECK (reviewer_id <> reviewee_id)
);
CREATE INDEX IF NOT EXISTS ratings_for_profile ON ratings (reviewee_id, id);

-- Password-reset links keep only a token hash. Legacy verification rows are removed on upgrade.
CREATE TABLE IF NOT EXISTS account_tokens (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    purpose TEXT NOT NULL CHECK (purpose IN ('verify', 'reset')),
    email TEXT NOT NULL,
    session_version INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    used_at INTEGER
);

-- Rate counters survive restarts and work across the application's processes.
CREATE TABLE IF NOT EXISTS rate_limits (
    key TEXT PRIMARY KEY,
    attempts INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);

-- Registration codes are server-keyed digests, never plain six-digit values.
-- Retained for old database compatibility; challenges are cleared at startup.
CREATE TABLE IF NOT EXISTS email_verifications (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    challenge_id TEXT NOT NULL UNIQUE,
    code_hash TEXT NOT NULL,
    email TEXT NOT NULL,
    session_version INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    sent_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 5),
    used_at INTEGER
);

-- Moderation retains evidence instead of deleting transactions and conversations.
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES items(id),
    reporter_id INTEGER NOT NULL REFERENCES users(id),
    reason TEXT NOT NULL CHECK (length(reason) BETWEEN 10 AND 1000),
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'resolved', 'dismissed')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_report_per_person
    ON reports (item_id, reporter_id) WHERE state = 'open';

CREATE TABLE IF NOT EXISTS moderation_log (
    id INTEGER PRIMARY KEY,
    admin_id INTEGER NOT NULL REFERENCES users(id),
    action TEXT NOT NULL,
    item_id INTEGER REFERENCES items(id),
    user_id INTEGER REFERENCES users(id),
    reason TEXT NOT NULL CHECK (length(reason) BETWEEN 10 AND 1000),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Each loan keeps the exact proposal accepted by both participants.
CREATE TABLE IF NOT EXISTS loan_agreements (
    transaction_id INTEGER PRIMARY KEY REFERENCES transactions(id),
    thread_id INTEGER NOT NULL REFERENCES message_threads(id),
    version INTEGER NOT NULL DEFAULT 1,
    proposed_by INTEGER NOT NULL REFERENCES users(id),
    accepted_at TEXT,
    start_date TEXT NOT NULL,
    due_date TEXT NOT NULL,
    collection_details TEXT NOT NULL,
    exchange_item_id INTEGER REFERENCES items(id),
    exchange_item_name TEXT NOT NULL DEFAULT '',
    exchange_revision INTEGER,
    owner_handover INTEGER NOT NULL DEFAULT 0,
    member_handover INTEGER NOT NULL DEFAULT 0,
    dispute_open INTEGER NOT NULL DEFAULT 0,
    owner_username TEXT NOT NULL,
    member_username TEXT NOT NULL,
    owner_email TEXT,
    member_email TEXT
);
CREATE TABLE IF NOT EXISTS loan_events (
    id INTEGER PRIMARY KEY,
    transaction_id INTEGER NOT NULL REFERENCES transactions(id),
    actor_id INTEGER REFERENCES users(id),
    action TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS loan_event_history ON loan_events(transaction_id, id);
-- Protect the timeline against accidental application edits or deletion.
CREATE TRIGGER IF NOT EXISTS loan_events_no_update BEFORE UPDATE ON loan_events
BEGIN
    SELECT RAISE(ABORT, 'Loan events are append-only');
END;
CREATE TRIGGER IF NOT EXISTS loan_events_no_delete BEFORE DELETE ON loan_events
BEGIN
    SELECT RAISE(ABORT, 'Loan events are append-only');
END;
