-- Batch announcements: short updates a trainer (or admin) posts to one batch.
-- Additive only: existing courses, batches, trainees and enrollments are unchanged.
-- Apply to the target LMS database after review.
CREATE TABLE IF NOT EXISTS "BatchAnnouncement" (
    id bigserial PRIMARY KEY,
    "trainingBatchId" integer NOT NULL REFERENCES "TrainingBatch"(id) ON DELETE CASCADE,
    "authorId" text NOT NULL REFERENCES "User"(id),
    title varchar(120) NOT NULL CHECK (length(btrim(title)) > 0),
    body text NOT NULL CHECK (length(body) BETWEEN 1 AND 2000),
    "createdAt" timestamp NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS "BatchAnnouncement_batch_created_idx"
    ON "BatchAnnouncement" ("trainingBatchId", "createdAt" DESC);
