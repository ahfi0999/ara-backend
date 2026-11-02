-- Apply to the target LMS database after reviewing the local batch workflow.
-- Additive: existing courses, trainees, enrollments and CRM data are unchanged.
CREATE TABLE IF NOT EXISTS "BatchAttendance" (
    "sessionId" text NOT NULL REFERENCES "ZoomSession"(id),
    "userId" text NOT NULL REFERENCES "User"(id),
    status text NOT NULL CHECK (status IN ('PRESENT','LATE','ABSENT','EXCUSED')),
    "markedBy" text NOT NULL,
    "updatedAt" timestamp NOT NULL DEFAULT now(),
    PRIMARY KEY ("sessionId", "userId")
);
