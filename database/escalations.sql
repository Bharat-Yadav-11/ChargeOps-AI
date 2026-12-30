CREATE TABLE IF NOT EXISTS escalation_tickets (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('normal', 'high', 'urgent')),
    reason TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'pending_review', 'resolved')),
    created_at TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    incident_key TEXT,
    review_requested_at TEXT,
    resolved_at TEXT,
    UNIQUE (session_id, idempotency_key),
    UNIQUE (session_id, reason, incident_key),
    CHECK (
        (status = 'open' AND review_requested_at IS NULL AND resolved_at IS NULL)
        OR (status = 'pending_review' AND review_requested_at IS NOT NULL AND resolved_at IS NULL)
        OR (status = 'resolved' AND review_requested_at IS NOT NULL AND resolved_at IS NOT NULL)
    )
);
