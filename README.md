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
- `app/models.py`: SQLAlchemy ORM models for the existing LMS schema.
- `app/orm.py`: SQLAlchemy engine and ORM session/transaction management.
- `app/database.py`: SQLAlchemy Core adapter for parameterized aggregate/report SQL.

LMS_DATABASE_URL points to the existing, provisioned PostgreSQL database.

This repository currently targets the existing schemas; it does not yet provide
an automated bootstrap for empty databases. Obtain the approved schema/database
from the database owner. Do not use SQLAlchemy create_all as a migration substitute.
For RDS verify-full TLS, `certificates/rds-ap-south-1-bundle.pem` is a public CA bundle.
Set sslrootcert in each local database URL to its path on that machine. Never copy
a colleague's absolute Windows path. Database network access must be configured separately.

## Providers and scheduled work

All database, AWS, sign-in, mail and AI credentials live only
in this repository's local .env or deployment secret store. .env.example lists names
without credentials. Missing provider credentials keep those integrations unavailable.
Provider redirect URIs must use the frontend origin.

Configure your backend scheduler to call these endpoints with
`Authorization: Bearer <CRON_SECRET>` (jobs reject missing/invalid secrets):

| Path | Existing schedule |
| --- | --- |
| /api/lms/cron/recordings | Every 10 minutes (Zoom cloud recordings -> Vimeo -> batches) |

On a long-running server, `RECORDING_SYNC_MINUTES=10` runs the recording sync in-process
instead; on Lambda leave it at 0 and use the scheduled call above (never both).

Do not enable duplicate schedulers. Frontend legacy cron paths only forward HTTP;
the frontend does not store the scheduler secret.
Jobs can send real messages; configure providers and approvals before enabling them.

Sign-in tables are added by an explicit migration (preview without `--apply`):

```sh
.venv/Scripts/python scripts/migrate_local_identity.py --apply --database fionalms_dev
```

It creates the account, role, session and 2-step login tables and the four LMS roles.
Administrators then create accounts in the LMS; people set their password from the emailed link.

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
access holds. New enrollments (including bulk) expire six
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

The websites run on AWS Lambda: https://learn-dev.arasolutions.in (Dev) and
https://learn.arasolutions.in (production). File uploads
use authorized direct-to-S3 POSTs followed by backend verification; file bytes
do not pass through Lambda's buffered request body.

Promote changes with a pull request from `dev` to `main`. Backend CI deploys the Dev
Lambda after checks pass. On main, Backend CI runs tests and the container smoke
check, packages that commit, and deploys Lambda using short-lived GitHub OIDC
credentials. The AWS role trusts only this repository's main branch and permits
code updates on `fiona-backend-prod` only. No AWS access keys are stored in GitHub.
Deployment verifies the package digest, health endpoint, and unauthenticated
access rejection. Failed verification restores the previous code. Configuration,
secrets, memory, database schema and IAM permissions are not changed by CI.
To retry the current main release, run Backend CI manually on main in Actions.

The frontend repository deploys its own website Lambdas from the same branches.
Frontend and backend releases are not atomic; keep API changes backward compatible.
Database migrations are separate, reviewed operations, not automatic CI steps.

The first production administrator and authenticated end-to-end database/sign-in
acceptance remain outstanding.

## Learner playback progress

Apply the additive migration before running this feature in a new environment:
`python scripts/migrate_learning_playback.py --apply --database <approved-database>`.
Development target `fionalms_dev` has been migrated locally. No production migration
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
