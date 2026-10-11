# Fiona backend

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

Configure AUTH0_ISSUER and AUTH0_AUDIENCE to match the frontend's Auth0 API.
The API verifies bearer-token signatures, issuer, audience and permissions itself.
AUTH0_MANAGEMENT_CLIENT_ID/SECRET belong here for user/role administration.
AUTH0_CLIENT_ID is the web application's public ID used for password-reset requests;
the backend does not need its web login client secret or Next.js session secret.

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

All database, AWS, Auth0 Management, mail, AI and messaging credentials live only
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

Do not enable duplicate schedulers. Frontend legacy cron paths only forward HTTP;
the frontend no longer configures Vercel cron or stores the scheduler secret.
Jobs can send real messages; configure providers and approvals before enabling them.

Auth0 role provisioning is a backend operation:

```sh
.venv/Scripts/python scripts/setup_auth0.py
```

Default is an offline preview. Applying requires explicit
`--apply --tenant your-tenant.auth0.com --resource-id API_RESOURCE_ID` and authorized
Management API credentials. It reconciles the four LMS roles while preserving
permissions for unrelated APIs. Assign the initial admin separately in Auth0.

## Validate and share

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
the production Auth0 connection/audience, and an execution role limited to logs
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

The first production administrator and authenticated end-to-end database/Auth0
acceptance remain outstanding. CRM's continuous recording worker is intentionally
not started by Lambda; CRM worker and streaming compatibility remain separate work.
