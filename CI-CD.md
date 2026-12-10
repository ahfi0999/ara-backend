# Branches and delivery

Use the same flow in both repositories:

1. Push working changes to `dev` (or merge a feature pull request into Dev).
2. Wait for GitHub Actions checks and test the Dev application.
3. Open a pull request with base `qa`, compare `dev`. Merge after checks pass, then test QA.
4. Open a pull request with base `main`, compare `qa` after QA acceptance.

Use merge commits for environment promotions, preserving shared branch history. Do not squash Dev-to-QA or QA-to-Main promotions. If a hotfix is made on Main, merge it back into QA and Dev.

Checks run on pushes and pull requests to all three branches. The promotion check rejects pull requests to QA from branches other than Dev, and to Main from branches other than QA. GitHub branch protection must require these checks to prevent bypassing them.

## Deployment

Backend Dev and QA: Backend CI deploys `fiona-backend-dev` (from `dev`) and `fiona-backend-qa` (from `qa`) in AWS Mumbai after both required jobs succeed, the same way as Main below. Each branch has its own OIDC role (`fiona-github-dev-deploy`, `fiona-github-qa-deploy`) that can update only its own function's code. The roles match this repository by its fixed GitHub ID, so renaming the repository does not break them. A push does not promote code to the next environment. The older Render Dev and QA services still follow their branches until they are switched off.

Frontend: native Vercel GitHub integration deploys `dev`, `qa`, and `main` to the Fiona Dev, QA, and Prod projects respectively. Each project uses its own saved environment variables. The older token-based Actions deployment stays disabled (`VERCEL_CD_ENABLED` is not true); native integration needs no Vercel token in GitHub. Vercel builds independently of Actions; branch protections gate QA/Main merges.

Backend Main: Backend CI deploys `fiona-backend-prod` in AWS Mumbai after both required jobs succeed. GitHub obtains short-lived AWS credentials through OIDC, restricted to this repository's `main` branch. The role can read/update only this function's code; it cannot change configuration, secrets, IAM roles or databases. The existing 3008 MB setting stays unchanged. A manual Backend CI run on Main can retry deployment.

The deployment checks the uploaded package digest, public health and rejection of unauthenticated API calls. Verification failure restores the previous package and fails the workflow. Frontend and backend deployment are independent, so releases must retain API compatibility. Production administrator setup and authenticated application acceptance are separate from pipeline verification.

Never commit .env files or cloud tokens. PR checks use placeholder authentication settings and require no deployment secrets. Keep environment databases, sign-in secrets, and storage prefixes separate.

## Failures and rollback

Open the failed Actions run and fix the reported test/build issue before promotion. For an application regression, revert the relevant commit through a pull request and deploy the revert. A code rollback does not undo database migrations; schema changes need a separately reviewed, backwards-compatible migration plan.

The initial rollout uses normal Dev-to-QA and QA-to-Main pull requests, including the application changes on those branches. Review their diffs before merging; installing CI does not by itself approve a production release.
