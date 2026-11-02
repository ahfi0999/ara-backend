-- Class recordings: Zoom cloud recordings copied to Vimeo and shown to the matching batch.
-- Additive only: no existing table changes.
CREATE TABLE IF NOT EXISTS "ClassRecording" (
    id text PRIMARY KEY,
    "zoomAccountId" text NOT NULL REFERENCES "ZoomAccount"(id),
    "meetingUuid" text NOT NULL UNIQUE,
    "meetingId" text NOT NULL,
    topic text NOT NULL,
    "recordedAt" timestamp NOT NULL,
    "durationMinutes" integer,
    "sessionId" text REFERENCES "ZoomSession"(id),
    "trainingBatchId" integer REFERENCES "TrainingBatch"(id),
    "vimeoUri" text,
    "playerUrl" text,
    status text NOT NULL CHECK (status IN ('UPLOADING','PROCESSING','READY','FAILED')),
    error text,
    hidden boolean NOT NULL DEFAULT false,
    "createdAt" timestamp NOT NULL DEFAULT now(),
    "updatedAt" timestamp NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS "ClassRecording_batch_idx" ON "ClassRecording" ("trainingBatchId", "recordedAt" DESC);
