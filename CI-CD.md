# Branches and delivery

Use the same flow in both repositories:

1. Push working changes to `dev` (or merge a feature pull request into Dev).
2. Wait for GitHub Actions checks and test the Dev application.
3. Open a pull request with base `main`, compare `dev`, after Dev acceptance. Merge after checks pass.

Use a merge commit for the Dev-to-Main promotion, preserving shared branch history; do not squash it. If a hotfix is made on Main, merge it back into Dev.

Checks run on pushes and pull requests to both branches. The promotion check rejects pull requests to Main from branches other than Dev. GitHub branch protection must require these checks to prevent bypassing them.

## Deployment

Backend Dev: Backend CI deploys `fiona-backend-dev` (from `dev`) in AWS Mumbai after both required jobs succeed, the same way as Main below. Its OIDC role (`fiona-github-dev-deploy`) can update only that function's code and matches this repository by its fixed GitHub ID, so renaming the repository does not break it. A push does not promote code to the next environment. The older Render Dev service still follows its branch until it is switched off.

Frontend: the frontend repository deploys its own Dev website Lambda (https://learn-dev.arasolutions.in) after its checks pass; see its CI-CD.md.

Backend Main: Backend CI deploys `fiona-backend-prod` in AWS Mumbai after both required jobs succeed. GitHub obtains short-lived AWS credentials through OIDC, restricted to this repository's `main` branch. The role can read/update only this function's code; it cannot change configuration, secrets, IAM roles or databases. The existing 3008 MB setting stays unchanged. A manual Backend CI run on Main can retry deployment.

The deployment checks the uploaded package digest, public health and rejection of unauthenticated API calls. Verification failure restores the previous package and fails the workflow. Frontend and backend deployment are independent, so releases must retain API compatibility. Production administrator setup and authenticated application acceptance are separate from pipeline verification.

Never commit .env files or cloud tokens. PR checks use placeholder authentication settings and require no deployment secrets. Keep environment databases, sign-in secrets, and storage prefixes separate.

## Failures and rollback

Open the failed Actions run and fix the reported test/build issue before promotion. For an application regression, revert the relevant commit through a pull request and deploy the revert. A code rollback does not undo database migrations; schema changes need a separately reviewed, backwards-compatible migration plan.

Releases use a normal Dev-to-Main pull request, including the application changes on Dev. Review their diffs before merging; installing CI does not by itself approve a production release.
