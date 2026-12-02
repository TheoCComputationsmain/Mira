-- Mira schema. Every statement is idempotent so the same file runs on SQLite
-- locally and Neon Postgres in production.

CREATE TABLE IF NOT EXISTS mira_users (
    id TEXT PRIMARY KEY,
    email TEXT,
    email_hash TEXT,
    display_name TEXT,
    timezone TEXT NOT NULL DEFAULT 'UTC',
    tier TEXT NOT NULL DEFAULT 'free',
    tier_source TEXT NOT NULL DEFAULT 'free',
    tier_expires_at TEXT,
    referral_code TEXT,
    referred_by TEXT,
    email_verified_at TEXT,
    device_hash TEXT,
    last_seen_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mira_users_email_hash ON mira_users(email_hash);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mira_users_referral_code ON mira_users(referral_code);

CREATE TABLE IF NOT EXISTS mira_sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    device_hash TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_mira_sessions_user ON mira_sessions(user_id, created_at);

CREATE TABLE IF NOT EXISTS mira_auth_tokens (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    purpose TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_mira_auth_tokens_user ON mira_auth_tokens(user_id, purpose);

CREATE TABLE IF NOT EXISTS mira_memory (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    mem_key TEXT NOT NULL,
    content TEXT,
    content_hash TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mira_memory_key ON mira_memory(user_id, kind, mem_key);

CREATE TABLE IF NOT EXISTS mira_tasks (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    title TEXT NOT NULL,
    template TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    schedule_minutes INTEGER NOT NULL,
    next_run_at TEXT,
    last_run_at TEXT,
    last_claimed_at TEXT,
    run_count INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    circuit_open_until TEXT,
    safe_hold_reason TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mira_tasks_due ON mira_tasks(status, next_run_at);
CREATE INDEX IF NOT EXISTS idx_mira_tasks_user ON mira_tasks(user_id, status);

CREATE TABLE IF NOT EXISTS mira_task_runs (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    slot TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    summary TEXT,
    detail_json TEXT,
    grant_request_id TEXT,
    source TEXT NOT NULL DEFAULT 'cron',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mira_runs_user ON mira_task_runs(user_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_mira_runs_task ON mira_task_runs(task_id, started_at DESC);

CREATE TABLE IF NOT EXISTS mira_approvals (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    grant_request_id TEXT NOT NULL UNIQUE,
    approval_url TEXT,
    receipt_url TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    decision TEXT,
    action_json TEXT NOT NULL DEFAULT '{}',
    scope_hash TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    requested_at TEXT NOT NULL,
    polled_at TEXT,
    expires_at TEXT,
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_mira_approvals_pending ON mira_approvals(status, requested_at);

CREATE TABLE IF NOT EXISTS mira_idempotency (
    key TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    response_json TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT
);

CREATE TABLE IF NOT EXISTS mira_inbound_events (
    id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    event_key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (channel, event_key)
);

CREATE TABLE IF NOT EXISTS mira_channel_links (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    external_hash TEXT NOT NULL,
    channel_ref TEXT,
    created_at TEXT NOT NULL,
    verified_at TEXT,
    UNIQUE (channel, external_hash)
);
CREATE INDEX IF NOT EXISTS idx_mira_channel_user ON mira_channel_links(user_id, channel);

CREATE TABLE IF NOT EXISTS mira_referrals (
    id TEXT PRIMARY KEY,
    referrer_user_id TEXT NOT NULL,
    invitee_user_id TEXT,
    code TEXT NOT NULL,
    invitee_email_hash TEXT,
    device_hash TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    reason TEXT,
    verified_task_id TEXT,
    created_at TEXT NOT NULL,
    verified_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mira_referrals_email ON mira_referrals(invitee_email_hash);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mira_referrals_device ON mira_referrals(device_hash);
CREATE INDEX IF NOT EXISTS idx_mira_referrals_referrer ON mira_referrals(referrer_user_id, status);

CREATE TABLE IF NOT EXISTS mira_referral_milestones (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    milestone INTEGER NOT NULL,
    reward_tier TEXT NOT NULL,
    granted_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    verified_count INTEGER NOT NULL,
    applied INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mira_milestones_user ON mira_referral_milestones(user_id, milestone);

CREATE TABLE IF NOT EXISTS mira_execution_ledger (
    user_id TEXT NOT NULL,
    day TEXT NOT NULL,
    seconds_used INTEGER NOT NULL DEFAULT 0,
    runs INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, day)
);

CREATE TABLE IF NOT EXISTS mira_push_subscriptions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    endpoint_hash TEXT NOT NULL UNIQUE,
    subscription_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_seen_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_mira_push_user ON mira_push_subscriptions(user_id);

CREATE TABLE IF NOT EXISTS mira_notifications (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT,
    url TEXT,
    created_at TEXT NOT NULL,
    read_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_mira_notifications_user ON mira_notifications(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS mira_briefs (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    day TEXT NOT NULL,
    proof_code TEXT NOT NULL UNIQUE,
    summary_json TEXT NOT NULL,
    share_url TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (user_id, day)
);
CREATE INDEX IF NOT EXISTS idx_mira_briefs_user ON mira_briefs(user_id, day DESC);

CREATE TABLE IF NOT EXISTS mira_billing_events (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    event_key TEXT NOT NULL UNIQUE,
    user_id TEXT,
    email_hash TEXT,
    plan TEXT,
    amount REAL,
    currency TEXT,
    status TEXT,
    payload_hash TEXT,
    payment_ref TEXT,
    created_at TEXT NOT NULL,
    applied_at TEXT
);

CREATE TABLE IF NOT EXISTS mira_audit_log (
    id TEXT PRIMARY KEY,
    user_id TEXT,
    action TEXT NOT NULL,
    detail_hash TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mira_audit_user ON mira_audit_log(user_id, created_at DESC);
