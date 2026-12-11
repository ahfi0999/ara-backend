-- 2-step login with an authenticator app (app/two_step.py). Additive only: four columns on our
-- own "AuthUser" table; nothing else changes.

-- The authenticator secret, encrypted. Written when setup starts; used once "mfaEnabled" is on.
ALTER TABLE "AuthUser" ADD COLUMN IF NOT EXISTS "mfaSecret" text;
ALTER TABLE "AuthUser" ADD COLUMN IF NOT EXISTS "mfaEnabled" boolean NOT NULL DEFAULT false;
-- SHA-256 hashes of the backup codes not used yet.
ALTER TABLE "AuthUser" ADD COLUMN IF NOT EXISTS "mfaBackupCodes" jsonb NOT NULL DEFAULT '[]'::jsonb;
-- The last 30-second step accepted, so the same code cannot be used twice.
ALTER TABLE "AuthUser" ADD COLUMN IF NOT EXISTS "mfaLastStep" bigint;
