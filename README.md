# ARA Solutions LMS backend

FastAPI + SQLAlchemy + PostgreSQL. This folder is an independent repository root.
No Node.js, Next.js source, frontend folder, or Prisma runtime is required.

## Run locally

Use Python 3.12. From this directory:

```sh
python -m venv .venv
# Windows PowerShell:
.venv/Scripts/python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
.venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

On Linux/macOS use `.venv/bin/python` and `cp .env.example .env`.
API docs: http://127.0.0.1:8000/docs. Health: `/health/live`.
Use a reachable bind address and your deployment's network controls when frontend
and backend run on different hosts. Configure frontend FASTAPI_INTERNAL_URL accordingly.

Sign-in is our own: accounts, roles, sessions and 2-step login live in the LMS database
(`app/identity_local.py`, `app/auth_local.py`, `app/two_step.py`). Set AUTH_JWT_SECRET (at least
32 random characters), APP_BASE_URL and the email settings in `.env.example`. The frontend calls
`/api/auth/*` from its server and keeps the session in an httpOnly cookie; the API verifies the
short-lived access token's signature, issuer, audience and permissions itself.

## Data and business logic

- `app/main.py`: FastAPI application and router registration.
- `app/*.py`: LMS APIs, authorization, enrollment, users, reporting and integrations.
- `app/lead_management/`: CRM APIs, agents, integrations and scheduled jobs.
- `app/models.py`: SQLAlchemy ORM models for the existing LMS schema.
- `app/orm.py`: SQLAlchemy engine and ORM session/transaction management.
- `app/database.py`: SQLAlchemy Core adapter for parameterized aggregate/report SQL.
- `app/lead_management/database.py`: separate SQLAlchemy engine and tenant transactions.

LMS_DATABASE_URL and LEAD_MANAGEMENT_APP_DATABASE_URL point to the existing,
provisioned PostgreSQL databases. They can share an RDS instance with separate
databases. CRM requires a restricted role without SUPERUSER/BYPASSRLS and the
configured tenant. Never use a database owner's credentials for CRM requests.

This repository currently targets the existing schemas; it does not yet provide
an automated bootstrap for empty databases. Obtain the approved schema/database
from the database owner. Do not use SQLAlchemy create_all as a migration substitute.
For RDS verify-full TLS, `certificates/rds-ap-south-1-bundle.pem` is a public CA bundle.
Set sslrootcert in each local database URL to its path on that machine. Never copy
a colleague's absolute Windows path. Database network access must be configured separately.

## Providers and scheduled work

All database, AWS, sign-in, mail, AI and messaging credentials live only
in this repository's local .env or deployment secret store. .env.example lists names
without credentials. Missing provider credentials keep those integrations unavailable.
LEAD_MANAGEMENT_WEB_APP_URL and provider redirect URIs must use the frontend origin.

Configure your backend scheduler to call these endpoints with
`Authorization: Bearer <CRON_SECRET>` (jobs reject missing/invalid secrets):

| Path | Existing schedule |
| --- | --- |
| /api/lead-management/cron/campaigns | Every minute |
| /api/lead-management/cron/gmail | Every 5 minutes |
| /api/lead-management/cron/dedup | Every 6 hours |
| /api/lms/cron/recordings | Every 10 minutes (Zoom cloud recordings -> Vimeo -> batches) |

On a long-running server, `RECORDING_SYNC_MINUTES=10` runs the recording sync in-process
instead; on Lambda leave it at 0 and use the scheduled call above (never both).

Do not enable duplicate schedulers. Frontend legacy cron paths only forward HTTP;
the frontend no longer configures Vercel cron or stores the scheduler secret.
Jobs can send real messages; configure providers and approvals before enabling them.

Sign-in tables are added by an explicit migration (preview without `--apply`):

```sh
.venv/Scripts/python scripts/migrate_local_identity.py --apply --database fionalms_dev
```

It creates the account, role, session and 2-step login tables and the four LMS roles.
Environments that used Auth0 before copy their accounts and roles once with
`scripts/import_auth0_identities.py` (preview by default; see its docstring). Account ids
are kept, so enrollments and progress stay attached; people set a new password with
"Forgot password". That script is the only code that still contacts Auth0.

## Validate and share

## Trainee profiles and access management

Apply the additive migration before deploying this version (never run schema
creation at application startup). For the approved development database:

```powershell
.venv/Scripts/python scripts/migrate_trainee_access.py --apply --database fionalms_dev
```

The default invocation without `--apply` previews the SQL. It adds
`TraineeAccessState` and `TraineeAccessAudit`; existing IDs, dates and enrollments
are not rewritten. Apply the reviewed SQL separately through the database owner's
deployment process for other environments.

Admin APIs under `/api/lms/admin/trainee-management` support mandatory demographic
profiles, course enrollment, course-scoped batch placement, renewal and manual
access holds. New enrollments (including bulk and CRM onboarding) expire six
calendar months later, clamping month-end dates. Admin date inputs use UTC;
expiry is exclusive at 00:00 UTC on the chosen date. Existing unlimited enrollments
stay unlimited. Renewal preserves progress and does not remove holds or account blocks.

Policy precedence: identity block / no remaining current access after expiry →
Blocked; manual hold → Inactive; current active enrollment → Active; existing
all-enrollments-completed rule → Completed; otherwise Inactive. An expired course
does not block a different current course. Expiry is evaluated on reads, without a
scheduled job or automatically changing sign-in access. Completed business
semantics remain provisional. Payment due dates never automatically apply holds.

LMS block actions also record a local denial so existing tokens cannot read course
content. Use the LMS block/unblock action; it also signs the person out at once. Previously delivered
video URLs and signed file URLs cannot be recalled; hosting restrictions remain necessary.
Profile details are not copied into the audit log. Audit retention requires the
deployment owner's privacy policy; deleting a user removes profile/access-state
records but preserves the administrator action history.

Focused tests use temporary PostgreSQL tables and rollback all test data:

```powershell
$env:DASHBOARD_DB_TESTS='1'
.venv/Scripts/python -m pytest tests/test_trainee_management.py tests/test_user_status_db.py tests/test_dashboard_overview.py -q
```

```sh
.venv/Scripts/python -m pytest -q
```

Unit tests mock providers. Scripts named check_* are additional migration/integration
checks; read them and configure a disposable or approved test database before running.
Create the repository from this folder only. Commit app, tests, scripts, requirements,
.env.example and the public CA. Never commit .env, .venv, .runtime, caches or logs.
No frontend checkout is required to install, test or run the API.

Authenticated browser acceptance and real external-provider acceptance remain
outstanding; code separation does not establish production readiness.

## Production Lambda deployment

The Lambda entry point is `app.lambda_handler.handler` (Python 3.12, x86_64).
Build a ZIP with `python scripts/package_lambda.py`; the output is
`.runtime/lambda-backend.zip`. The builder downloads Linux wheels and includes
only application code, dependencies and the public RDS certificate bundle.
Install `requirements-lambda.txt` to run the adapter outside the packaged build.
Render continues to use `requirements.txt` and Uvicorn unchanged.

The backend is deployed in Mumbai as `fiona-backend-prod` with the approved
3008 MB memory setting, a 60-second timeout and no provisioned concurrency.
The initial 4096 MB request was rejected by the account's memory quota.
Health and missing/invalid-token checks passed on the live Lambda function.
The function uses a restricted production database login with verify-full TLS,
the production sign-in settings, and an execution role limited to logs
and production S3 object prefixes. CloudWatch logs retain 14 days.
The current database connection uses the existing public RDS endpoint; no VPC,
NAT Gateway or database network-rule changes were made for this deployment.

The production frontend is `https://fiona-frontend-prod.vercel.app`. File uploads
use authorized direct-to-S3 POSTs followed by backend verification; file bytes
do not pass through Lambda's buffered request body.

Promote changes with pull requests: `dev` -> `qa` -> `main`. Render deploys Dev
and QA after checks pass. On main, Backend CI runs tests and the container smoke
check, packages that commit, and deploys Lambda using short-lived GitHub OIDC
credentials. The AWS role trusts only this repository's main branch and permits
code updates on `fiona-backend-prod` only. No AWS access keys are stored in GitHub.
Deployment verifies the package digest, health endpoint, and unauthenticated
access rejection. Failed verification restores the previous code. Configuration,
secrets, memory, database schema and IAM permissions are not changed by CI.
To retry the current main release, run Backend CI manually on main in Actions.

Vercel independently deploys frontend branches to their corresponding projects.
Frontend and backend releases are not atomic; keep API changes backward compatible.
Database migrations are separate, reviewed operations, not automatic CI steps.

The first production administrator and authenticated end-to-end database/sign-in
acceptance remain outstanding. CRM's continuous recording worker is intentionally
not started by Lambda; CRM worker and streaming compatibility remain separate work.

## Leads-only workspace

The client uses `/api/lms/leads` for source totals, lead creation/editing/history,
and conversion to an LMS trainee. All legacy `/api/lms/crm` routes and CRM routes
under `/api/lead-management` return 403, except identity, read-only LMS adapters,
and the specific lead-intake/account-connection paths described below. The CRM recording worker is disabled. Legacy source
and existing records are retained; adding/editing leads does not send messages.

Before deploying this feature to an environment, apply its explicit migration:

```sh
python scripts/migrate_lead_conversion.py
python scripts/migrate_lead_conversion.py --apply --database fionalms_dev
```

Use the exact target database for QA/production; the script refuses a mismatch.
Only Dev was migrated during local implementation. CI does not migrate databases.

Conversion requires an email, available LMS course, running/upcoming batch with
capacity, and explicit confirmation. It reuses an existing trainee account and
enrollment, refuses staff/blocked identities, and saves a LeadConversion receipt
with the original source and verified actor in the LMS enrollment transaction.
The sign-in account and CRM are separate: retrying after partial failure reuses the
identity/receipt and repairs CRM status without a second enrollment. New accounts
use Forgot password; this operation does not send an invitation or reset email.

Tests: `python -m pytest tests/test_simple_leads.py`. Opt-in database tests require
`LEADS_DB_TESTS=1` and use rollback transactions / temporary LMS tables; external
identity calls are mocked.

### Incoming lead connections

The Leads-only policy allows the existing `/api/lead-management/leads/intake`,
`/webhooks/twilio`, `/cron/gmail`, `/auth/google/{authorize-url,callback,status,disconnect}`
and `/integrations/interakt` paths. Each retains its own key, signature, scheduler
secret or administrator authentication. Campaigns, inbox actions and other CRM
APIs remain blocked. Frontend equivalents use `/admin/lead-management/api/`.

- Website: configure backend `INTAKE_API_KEY`; the website **server** POSTs name,
  email and/or phone, optional notes/pageUrl, with `X-Intake-Key`. Never put this
  key into browser JavaScript. New submissions create a Website lead; matching
  email/phone reuses the contact. Conflicting matches return 409. Retries retain
  the original source and notes; intake does not grant marketing consent or trigger
  campaigns. Failures return error statuses instead of falsely acknowledging capture.
- WhatsApp/SMS: the existing receiver supports **Twilio**. Configure
  `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_WHATSAPP_FROM` (and SMS sender
  if used), and `TWILIO_WEBHOOK_URL` with the exact externally registered URL.
  Valid incoming messages create/link a lead. Status callbacks and STOP/START
  control messages do not create leads. Existing signature and message-id replay
  checks remain active. No outbound messages are sent by capture.
- Gmail: configure Google OAuth client/secret/redirect/state-secret and the shared
  enquiry mailbox, connect it using Lead connections, and set `GMAIL_SYNC_MODE=all`
  to admit new senders. Existing spam/bulk filtering remains active. Only shared
  inbound messages create leads; private mailbox contents are not copied into leads.
  Configure a scheduler with `CRON_SECRET` for `/cron/gmail`; configuring the secret
  alone does not install a scheduler. Verify the worker completes on the chosen host.
- Interakt: `/api/lead-management/webhooks/interakt` accepts signed `message_received`
  events. Set `INTERAKT_WEBHOOK_SECRET` to the secret registered in Interakt Developer
  Settings. Incoming webhook availability depends on the Interakt plan. Outbound
  contact sync is independent and does not enable incoming capture.
- Meta WhatsApp: `/api/lead-management/webhooks/meta` supports the verification
  challenge and SHA-256 signed events. Configure `META_APP_SECRET`, `META_VERIFY_TOKEN`,
  `META_WHATSAPP_BUSINESS_ACCOUNT_ID` and `META_WHATSAPP_PHONE_NUMBER_ID`. Register the
  callback and subscribe the app to the WABA and messages field. Only the configured
  WABA/number is accepted; status/system events do not create leads.
- Facebook/Instagram Lead Ads: use the same Meta callback and subscribe the app to the
  Page and leadgen field. Configure `META_PAGE_ID`, `META_PAGE_ACCESS_TOKEN` (Page access
  with leads_retrieval), `META_LEAD_FORM_IDS` (comma-separated allowlist), and
  `META_GRAPH_VERSION` (a supported version selected in the Meta app). The receiver
  retrieves selected-form leads server-side and maps standard full_name or first_name/
  last_name, email and phone_number fields. Custom forms must include email or phone.
  DMs are not supported. Provider retrieval failures return an error for retry.
- New Interakt/Meta receivers capture contacts as leads, not a full message inbox.
  Repeat messages reuse the lead and preserve its original source. No campaigns,
  automatic replies or marketing consent changes are triggered.

Set `LEAD_PUBLIC_BASE_URL` to the public HTTPS **FastAPI origin**, without the
`/api/lead-management` path. Register new Meta/Interakt callbacks directly on FastAPI;
these new webhook paths are not exposed through the legacy Next.js CRM proxy. For
local tests use a public HTTPS tunnel; localhost itself is unreachable to providers.
Keep dev, QA and production provider configuration separate.

The Connections dialog provides source-specific setup steps, callback copying,
a server-only website example and Gmail sign-in. `GET /api/lms/leads/integrations/setup/{provider}`
and `POST /api/lms/leads/integrations/check/{provider}` require administrator access.
Checks report missing setting names, never values; Twilio also performs a read-only
account credential check. No check sends messages or creates test leads. A successful
configuration check is not proof of callback delivery or scheduled Gmail imports.
Finish with an actual enquiry from each configured source and confirm it in Leads.
Administrators can now save provider details directly in Connections. PUT
`/api/lms/leads/integrations/setup/{provider}` accepts only that provider's allowlisted
fields. Blank secret inputs preserve saved values. Responses expose only presence,
never stored secrets. Settings are encrypted with Fernet in the LMS database's
`LeadConnectionSettings` table and scoped to the deployment tenant. Readers use
saved values immediately, falling back to environment settings for untouched fields.

Before deploying this feature, apply `scripts/migrate_lead_connections.py --apply
--database <approved-database>` and configure `LEAD_CONNECTION_ENCRYPTION_KEY` with
a Fernet key in the server's secret storage. Keep this key stable and back it up;
changing it without re-encryption makes saved credentials unreadable. It must not
be exposed to the frontend or committed. The development migration/key are prepared
locally; QA/production need their own migration and key.

Gmail save derives the callback URL from `LEAD_MANAGEMENT_WEB_APP_URL`, generates
an OAuth state secret if absent, and enables new-sender import. The administrator
still completes Google consent and configures a hosting scheduler for automatic
imports. Saving credentials alone does not provision that scheduler or register
external provider callbacks. No live connection is claimed until tested.

`GET /api/lms/leads/integrations` returns configuration presence only, never secrets.
The UI distinguishes setup from verified live delivery. Local development settings
had no website, Twilio, Google or scheduler credentials during implementation;
provider registrations and live message delivery have not been verified.

## Learner playback progress

Apply the additive migration before running this feature in a new environment:
`python scripts/migrate_learning_playback.py --apply --database <approved-database>`.
Development target `fionalms_dev` has been migrated locally. No QA/production migration
or deployment is implied.

The authenticated learner API under `/api/lms/trainee/lessons/{topicId}/playback`
returns saved position and accepts telemetry; `/playback/session` starts a playback
session. Identity comes only from the verified access token. Each request checks an
active, unexpired enrollment, a published course and account access restrictions.
One active playback session per learner prevents competing tabs/devices adding time.
Sequence numbers make retries idempotent; time credit is capped by server elapsed time.

The player saves every 15 seconds, on pause, topic changes and page exit (best effort).
It pauses when the browser tab becomes hidden. The last few seconds may be lost after
a browser crash or failed connection. Failed saves are retried while the page remains
open; unsaved progress is not persisted to browser storage. Resume position is distinct
from actual playback time and unique watched intervals. A lesson completes at 90%
unique coverage; seeking and replaying the same section cannot satisfy that threshold.
Course percentage is completed lessons / current total lessons. Lessons without video
are not automatically marked complete. Completed lessons remain completed on replay.

`TopicProgress` feeds module progress, watched hours and course resume; `Enrollment`
feeds trainee/trainer dashboards and report completion rates. Hours use two decimals.
Replays increase actual watched time, not unique completion. A daily AppEvent records
learning activity for active-user reports. Browser telemetry is not an exam/proctoring
or anti-tampering guarantee. Vimeo duration is supplied by the embedded player; replacing
a lesson's video with a different duration requires an explicit progress reset policy.
No Vimeo API token is needed for embedded player callbacks, provided embedding is allowed.

Verification: `PLAYBACK_DB_TESTS=1 python -m pytest tests/test_learning_playback.py
 tests/test_portals.py tests/test_program_content_order.py -q` (PowerShell: set the env
variable separately). Database test writes run inside rollback-only transactions.
