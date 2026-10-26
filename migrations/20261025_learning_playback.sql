-- Additive only; existing progress is preserved.
ALTER TABLE "TopicProgress" ADD COLUMN IF NOT EXISTS "watchedRanges" jsonb NOT NULL DEFAULT '[]';
ALTER TABLE "TopicProgress" ADD COLUMN IF NOT EXISTS "videoDurationSec" double precision NOT NULL DEFAULT 0;
ALTER TABLE "TopicProgress" ADD COLUMN IF NOT EXISTS "watchRemainder" double precision NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS "LearningPlaybackSession" (
  "userId" text PRIMARY KEY,
  "sessionId" uuid NOT NULL,
  "topicId" integer NOT NULL,
  "sequence" integer NOT NULL DEFAULT 0,
  "lastSeen" timestamp with time zone NOT NULL DEFAULT clock_timestamp()
);
