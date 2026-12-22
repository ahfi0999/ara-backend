-- A short name for each class recording, suggested by AI from what was said in the class
-- (Admin -> Setup -> AI). Shown in the lesson "Add link" picker; editors still choose the lesson name.
-- "aiTitle" is '' when no captions came within three days. Additive only.
ALTER TABLE "ClassRecording" ADD COLUMN IF NOT EXISTS "aiTitle" text;
ALTER TABLE "ClassRecording" ADD COLUMN IF NOT EXISTS "aiTitleTriedAt" timestamp;
