# Branches and delivery

Use the same flow in both repositories:

1. Push working changes to `dev` (or merge a feature pull request into Dev).
2. Wait for GitHub Actions checks and test the Dev application.
3. Open a pull request with base `qa`, compare `dev`. Merge after checks pass, then test QA.
4. Open a pull request with base `main`, compare `qa` after QA acceptance.

Use merge commits for environment promotions, preserving shared branch history. Do not squash Dev-to-QA or QA-to-Main promotions. If a hotfix is made on Main, merge it back into QA and Dev.

Checks run on pushes and pull requests to all three branches. The promotion check rejects pull requests to QA from branches other than Dev, and to Main from branches other than QA. GitHub branch protection must require these checks to prevent bypassing them.

## Deployment

Backend: Render Dev and QA services follow their matching branches. Configure Auto-Deploy as "After CI Checks Pass". Render handles deployment after successful GitHub checks; a push does not promote code to the next environment.

Frontend: the deployment job runs after frontend checks on Dev and QA pushes. Repository variable `VERCEL_CD_ENABLED=true` enables it. Each GitHub environment (`dev`, `qa`) needs variables `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID` and secret `VERCEL_TOKEN`. Each project uses its own saved Vercel environment variables. Vercel's `--prod` flag publishes the stable URL of that Dev/QA project; it does not deploy the real production environment.

Main currently runs checks only. Production hosting and deployment must be configured before Main can release to users.

Never commit .env files or cloud tokens. PR checks use placeholder authentication settings and require no deployment secrets. Keep environment databases, Auth0 connections, and storage prefixes separate.

## Failures and rollback

Open the failed Actions run and fix the reported test/build issue before promotion. For an application regression, revert the relevant commit through a pull request and deploy the revert. A code rollback does not undo database migrations; schema changes need a separately reviewed, backwards-compatible migration plan.

The initial rollout uses normal Dev-to-QA and QA-to-Main pull requests, including the application changes on those branches. Review their diffs before merging; installing CI does not by itself approve a production release.
