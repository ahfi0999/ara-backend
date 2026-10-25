CREATE TABLE IF NOT EXISTS "LeadConnectionSettings" (
    "tenantId" text PRIMARY KEY,
    payload text NOT NULL,
    "updatedAt" timestamptz NOT NULL DEFAULT now()
);
