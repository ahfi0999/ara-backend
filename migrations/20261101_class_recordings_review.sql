-- Class recordings: recordings of meetings that are not linked to a class wait for an admin
-- (WAITING) instead of being copied, and non-class meetings can be set aside (IGNORED).
ALTER TABLE "ClassRecording" DROP CONSTRAINT IF EXISTS "ClassRecording_status_check";
ALTER TABLE "ClassRecording" ADD CONSTRAINT "ClassRecording_status_check"
    CHECK (status IN ('WAITING','UPLOADING','PROCESSING','READY','FAILED','IGNORED'));
