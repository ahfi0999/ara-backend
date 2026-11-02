-- Integration credentials managed from Admin -> Setup (e.g. Vimeo). Secrets are stored sealed
-- with the same key as Zoom tokens. Additive only.
CREATE TABLE IF NOT EXISTS "IntegrationCredential" (
    provider text PRIMARY KEY,
    credentials text NOT NULL,
    settings jsonb NOT NULL DEFAULT '{}'::jsonb,
    "updatedBy" text NOT NULL,
    "updatedAt" timestamp NOT NULL DEFAULT now()
);
