-- Additive migration: no existing profile, enrollment date or ID is rewritten.
CREATE TABLE IF NOT EXISTS "TraineeAccessState" (
  "userId" text PRIMARY KEY,
  profile jsonb,
  "manualHold" boolean NOT NULL DEFAULT false,
  "holdReason" text NOT NULL DEFAULT '',
  "identityBlocked" boolean NOT NULL DEFAULT false,
  "updatedAt" timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS "TraineeAccessAudit" (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  "userId" text NOT NULL,
  "actorId" text NOT NULL,
  action text NOT NULL,
  detail jsonb NOT NULL,
  "createdAt" timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS "TraineeAccessAudit_user_created" ON "TraineeAccessAudit" ("userId", "createdAt" DESC);
