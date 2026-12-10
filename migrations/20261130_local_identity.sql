-- Our own sign-in, replacing Auth0. Additive only: no existing table or column changes.
-- Account ids keep the ids the LMS already stores (Auth0 ids such as "auth0|..."), so
-- enrollments, progress and every other record stay attached after the switch.

CREATE TABLE IF NOT EXISTS "AuthUser" (
    id text PRIMARY KEY,
    email text NOT NULL,
    "emailVerified" boolean NOT NULL DEFAULT false,
    name text NOT NULL DEFAULT '',
    nickname text,
    picture text,
    "phoneNumber" text,
    "userMetadata" jsonb NOT NULL DEFAULT '{}'::jsonb,
    "appMetadata" jsonb NOT NULL DEFAULT '{}'::jsonb,
    -- pbkdf2_sha256$<iterations>$<salt>$<hex digest>. NULL: no password yet (invited, or
    -- copied from Auth0; the person sets one with "Forgot password").
    "passwordHash" text,
    "passwordChangedAt" timestamptz,
    blocked boolean NOT NULL DEFAULT false,
    -- Raised on password change, block and "sign out everywhere": older sessions and
    -- password links stop working.
    "tokenVersion" integer NOT NULL DEFAULT 1,
    "failedLogins" integer NOT NULL DEFAULT 0,
    "lockedUntil" timestamptz,
    "lastLogin" timestamptz,
    "loginsCount" integer NOT NULL DEFAULT 0,
    -- 'auth0': copied from Auth0 (Auth0 passwords cannot be copied).
    "importedFrom" text,
    "createdAt" timestamptz NOT NULL DEFAULT now(),
    "updatedAt" timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS "AuthUser_email_key" ON "AuthUser" (lower(email));

CREATE TABLE IF NOT EXISTS "AuthRole" (
    id text PRIMARY KEY,
    name text NOT NULL UNIQUE,
    description text NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS "AuthRolePermission" (
    "roleId" text NOT NULL REFERENCES "AuthRole"(id) ON DELETE CASCADE,
    permission text NOT NULL,
    PRIMARY KEY ("roleId", permission)
);

CREATE TABLE IF NOT EXISTS "AuthUserRole" (
    "userId" text NOT NULL REFERENCES "AuthUser"(id) ON DELETE CASCADE,
    "roleId" text NOT NULL REFERENCES "AuthRole"(id) ON DELETE CASCADE,
    PRIMARY KEY ("userId", "roleId")
);
CREATE INDEX IF NOT EXISTS "AuthUserRole_roleId_idx" ON "AuthUserRole" ("roleId");

-- One row per signed-in browser. Only a SHA-256 hash of the session token is stored.
CREATE TABLE IF NOT EXISTS "AuthSession" (
    id text PRIMARY KEY,
    "userId" text NOT NULL REFERENCES "AuthUser"(id) ON DELETE CASCADE,
    "tokenHash" text NOT NULL UNIQUE,
    "tokenVersion" integer NOT NULL,
    "createdAt" timestamptz NOT NULL DEFAULT now(),
    "lastSeenAt" timestamptz NOT NULL DEFAULT now(),
    "expiresAt" timestamptz NOT NULL,
    "revokedAt" timestamptz,
    "userAgent" text,
    ip text
);
CREATE INDEX IF NOT EXISTS "AuthSession_userId_idx" ON "AuthSession" ("userId");

-- Attempt counters for sign-in and password forms (per address and per email).
CREATE TABLE IF NOT EXISTS "AuthThrottle" (
    key text PRIMARY KEY,
    count integer NOT NULL,
    "resetAt" timestamptz NOT NULL
);

-- The four LMS roles and their permissions (as they were set up in Auth0). The one-time Auth0
-- import replaces these lists with the tenant's exact permissions.
INSERT INTO "AuthRole" (id, name, description) VALUES
    ('role_admin', 'admin', 'Administrator'),
    ('role_trainee', 'trainee', 'Trainee'),
    ('role_trainer', 'trainer', 'Trainer'),
    ('role_reporter', 'reporter', 'Reports only')
ON CONFLICT (name) DO NOTHING;

INSERT INTO "AuthRolePermission" ("roleId", permission)
SELECT r.id, p.permission FROM "AuthRole" r JOIN (VALUES
    ('admin', 'read:users'), ('admin', 'create:users'), ('admin', 'update:users'),
    ('admin', 'write:project_files'), ('admin', 'read:project_files'), ('admin', 'write:resources'),
    ('admin', 'read:resources'), ('admin', 'view:admin_page'), ('admin', 'read:training-programs'),
    ('admin', 'read:my-training'), ('admin', 'create:training-programs'), ('admin', 'update:training-programs'),
    ('admin', 'utils:upload_files'), ('admin', 'admin:dashboards'), ('admin', 'read:app_events'),
    ('admin', 'read:reports'), ('admin', 'read:assigned-training'), ('admin', 'read:assigned-progress'),
    ('admin', 'manage:trainer-assignments'),
    ('trainee', 'read:my-training'), ('trainee', 'read:project_files'), ('trainee', 'read:resources'),
    ('trainer', 'read:assigned-training'), ('trainer', 'read:assigned-progress'),
    ('trainer', 'read:project_files'), ('trainer', 'read:resources'),
    ('reporter', 'read:reports')
) AS p(role, permission) ON p.role = r.name
ON CONFLICT DO NOTHING;
