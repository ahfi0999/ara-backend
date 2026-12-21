-- Leads and the fees CRM moved to a separate CRM application, so the LMS no longer uses
-- these tables. Nothing else references them (their foreign keys only point out of them).
-- The separate lead_management databases are dropped as their own operation.
DROP TABLE IF EXISTS "CRMActivity";
DROP TABLE IF EXISTS "CRM";
DROP TABLE IF EXISTS "LeadConversion";
DROP TABLE IF EXISTS "LeadConnectionSettings";
DROP TYPE IF EXISTS "CRMStatus";
