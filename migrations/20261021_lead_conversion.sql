CREATE TABLE IF NOT EXISTS "LeadConversion" (
    "tenantId" text NOT NULL,
    "leadId" text NOT NULL,
    "userId" text NOT NULL REFERENCES "User"(id),
    "enrollmentId" integer NOT NULL REFERENCES "Enrollment"(id),
    "trainingProgramId" integer NOT NULL REFERENCES "TrainingProgram"(id),
    "trainingBatchId" integer,
    "actorId" text NOT NULL,
    snapshot jsonb NOT NULL,
    "createdAt" timestamp NOT NULL DEFAULT now(),
    PRIMARY KEY ("tenantId", "leadId")
);
