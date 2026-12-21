-- Class recordings an admin deleted from Vimeo (Admin -> Zoom -> Recordings -> Delete).
-- The row stays so the next Zoom check does not copy the recording again.
ALTER TABLE "ClassRecording" DROP CONSTRAINT IF EXISTS "ClassRecording_status_check";
ALTER TABLE "ClassRecording" ADD CONSTRAINT "ClassRecording_status_check"
    CHECK (status IN ('WAITING','UPLOADING','PROCESSING','READY','FAILED','IGNORED','DELETED'));
