from contextlib import asynccontextmanager
import re
from typing import Annotated
from fastapi import FastAPI, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from psycopg import OperationalError
from .auth import Principal, authenticate
from .database import close_pools
from .admin_search import router as admin_search_router
from .programs import router as programs_router
from .dashboard import router as dashboard_router
from .trainees import router as trainees_router
from .portals import router as portals_router
from .learning_playback import router as learning_playback_router
from .program_actions import router as program_actions_router
from .reports import router as reports_router
from .program_content import router as program_content_router
from .trainer_admin import router as trainer_admin_router
from .modules import router as modules_router
from .settings_api import router as settings_router
from .program_writes import router as program_writes_router
from .enrollments import router as enrollments_router
from .attachments import router as attachments_router
from .profile import router as profile_router
from .file_access import router as file_access_router
from .user_admin import router as user_admin_router
from .auth_local import router as auth_local_router
from .email_admin import router as email_admin_router
from .mail_api import router as mail_router
from .mailbox import router as mailbox_router
from .user_import import router as user_import_router
from .crm import router as crm_router
from .crm_onboarding import router as crm_onboarding_router
from .crm_views import router as crm_views_router
from .zoom_api import router as zoom_router
from .zoom_webhook import router as zoom_webhook_router
from .zoom_attendance import router as zoom_attendance_router
from .ai_helper import router as ai_helper_router
from .lead_management.identity import router as lead_identity_router
from .lead_management.people import router as lead_people_router
from .lead_management.catalog import router as lead_catalog_router
from .lead_management.programs import router as lead_programs_router
from .lead_management.cohorts import router as lead_cohorts_router
from .lead_management.views import router as lead_views_router
from .lead_management.summary import router as lead_summary_router
from .lead_management.workspace import router as lead_workspace_router
from .lead_management.lead_reads import router as lead_reads_router
from .lead_management.notes import router as lead_notes_router
from .lead_management.consent import router as lead_consent_router
from .lead_management.lead_lifecycle import router as lead_lifecycle_router
from .lead_management.lead_edit import router as lead_edit_router
from .lead_management.records import router as lead_records_router
from .lead_management.tasks import router as lead_tasks_router
from .lead_management.batch_sessions import router as lead_batch_sessions_router
from .lead_management.events import router as lead_events_router
from .lead_management.approvals import router as lead_approvals_router
from .lead_management.learner_reads import router as lead_learner_reads_router
from .lead_management.learner_assignments import router as lead_learner_assignments_router
from .lead_management.learner_fees import router as lead_learner_fees_router
from .lead_management.enrollments import router as lead_enrollments_router
from .lead_management.convert import router as lead_convert_router
from .lead_management.batch_board import router as lead_batch_board_router
from .lead_management.cases import router as lead_cases_router
from .lead_management.lead_create import router as lead_create_router
from .lead_management.lead_purge import router as lead_purge_router
from .lead_management.interakt import router as lead_interakt_router
from .lead_management.slack_rules import router as lead_slack_rules_router
from .lead_management.slack_targets import router as lead_slack_targets_router
from .lead_management.slack_workspace import router as lead_slack_workspace_router
from .lead_management.slack_share import router as lead_slack_share_router
from .lead_management.templates import router as lead_templates_router
from .lead_management.provider_oauth import router as lead_provider_oauth_router
from .lead_management.parties import router as lead_parties_router
from .lead_management.party_merge import router as lead_party_merge_router
from .lead_management.campaigns import router as lead_campaigns_router
from .lead_management.inbox_reads import router as lead_inbox_reads_router
from .lead_management.inbox_actions import router as lead_inbox_actions_router
from .lead_management.inbox_promote import router as lead_inbox_promote_router
from .lead_management.inbox_ai import router as lead_inbox_ai_router
from .lead_management.exotel_calls import router as lead_exotel_calls_router
from .lead_management.media_library import router as lead_media_library_router
from .lead_management.media_uploads import router as lead_media_uploads_router
from .lead_management.media_streams import router as lead_media_streams_router
from .lead_management.inbox_send import router as lead_inbox_send_router
from .lead_management.twilio_webhook import router as lead_twilio_webhook_router
from .lead_management.website_chat import router as lead_website_chat_router
from .lead_management.intake import router as lead_intake_router
from .lead_management.gmail_send import router as lead_gmail_send_router
from .lead_management.exotel_webhook import router as lead_exotel_webhook_router
from .lead_management.jobs import router as lead_jobs_router
from .lead_management.agent_reads import router as lead_agent_reads_router
from .lead_management.agent_actions import router as lead_agent_actions_router
from .lead_management.agent_forecast import router as lead_agent_forecast_router
from .lead_management.agent_edify import router as lead_agent_edify_router
from .lead_management.database import close_engine as close_lead_engine
from sqlalchemy.exc import OperationalError as SAOperationalError, TimeoutError as SATimeoutError


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Optional: check Zoom for new class recordings every RECORDING_SYNC_MINUTES.
    import asyncio
    from .class_recordings import background_sync
    task = asyncio.create_task(background_sync())
    try:
        yield
    finally:
        task.cancel()
        close_pools()
        close_lead_engine()


from .trainee_management import router as trainee_management_router
from .batch_workflow import router as batch_workflow_router
from .admin_activity import router as admin_activity_router
from .assignment_warnings import router as assignment_warnings_router
from .dashboard_alerts import router as dashboard_alerts_router

app = FastAPI(title='ARA Solutions LMS API', version='0.1.0', lifespan=lifespan)
from .simple_leads import router as simple_leads_router
app.include_router(simple_leads_router)
from .lead_connection_setup import router as lead_connection_setup_router
from .lead_management.lead_source_webhooks import router as lead_source_webhooks_router
app.include_router(lead_connection_setup_router)
app.include_router(lead_source_webhooks_router)
app.include_router(trainee_management_router)
app.include_router(batch_workflow_router)
from .trainer_workspace import router as trainer_workspace_router
app.include_router(trainer_workspace_router)
from .class_recordings import router as class_recordings_router
app.include_router(class_recordings_router)
from .vimeo_settings import router as vimeo_settings_router
app.include_router(vimeo_settings_router)
from .batch_classes import router as batch_classes_router
app.include_router(batch_classes_router)
app.include_router(admin_activity_router)
app.include_router(assignment_warnings_router)
app.include_router(dashboard_alerts_router)
app.include_router(admin_search_router)
app.include_router(programs_router)
app.include_router(dashboard_router)
app.include_router(trainees_router)
app.include_router(portals_router)
app.include_router(learning_playback_router)
app.include_router(program_actions_router)
app.include_router(reports_router)
app.include_router(program_content_router)
app.include_router(trainer_admin_router)
app.include_router(modules_router)
app.include_router(settings_router)
app.include_router(program_writes_router)
app.include_router(enrollments_router)
app.include_router(attachments_router)
app.include_router(profile_router)
app.include_router(file_access_router)
from .direct_uploads import router as direct_uploads_router
app.include_router(direct_uploads_router)
app.include_router(user_admin_router)
app.include_router(auth_local_router)
app.include_router(email_admin_router)
app.include_router(mail_router)
app.include_router(mailbox_router)
app.include_router(user_import_router)
app.include_router(crm_router)
app.include_router(crm_onboarding_router)
app.include_router(crm_views_router)
app.include_router(zoom_router)
app.include_router(zoom_webhook_router)
app.include_router(zoom_attendance_router)
app.include_router(ai_helper_router)
app.include_router(lead_identity_router)
app.include_router(lead_people_router)
app.include_router(lead_catalog_router)
app.include_router(lead_programs_router)
app.include_router(lead_cohorts_router)
app.include_router(lead_views_router)
app.include_router(lead_summary_router)
app.include_router(lead_workspace_router)
app.include_router(lead_reads_router)
app.include_router(lead_notes_router)
app.include_router(lead_consent_router)
app.include_router(lead_lifecycle_router)
app.include_router(lead_edit_router)
app.include_router(lead_records_router)
app.include_router(lead_tasks_router)
app.include_router(lead_batch_sessions_router)
app.include_router(lead_events_router)
app.include_router(lead_approvals_router)
app.include_router(lead_learner_reads_router)
app.include_router(lead_learner_assignments_router)
app.include_router(lead_learner_fees_router)
app.include_router(lead_enrollments_router)
app.include_router(lead_convert_router)
app.include_router(lead_batch_board_router)
app.include_router(lead_cases_router)
app.include_router(lead_create_router)
app.include_router(lead_purge_router)
app.include_router(lead_interakt_router)
app.include_router(lead_slack_rules_router)
app.include_router(lead_slack_targets_router)
app.include_router(lead_slack_workspace_router)
app.include_router(lead_slack_share_router)
app.include_router(lead_templates_router)
app.include_router(lead_provider_oauth_router)
app.include_router(lead_parties_router)
app.include_router(lead_party_merge_router)
app.include_router(lead_campaigns_router)
app.include_router(lead_inbox_reads_router)
app.include_router(lead_inbox_actions_router)
app.include_router(lead_inbox_promote_router)
app.include_router(lead_inbox_ai_router)
app.include_router(lead_exotel_calls_router)
app.include_router(lead_media_library_router)
app.include_router(lead_media_uploads_router)
app.include_router(lead_media_streams_router)
app.include_router(lead_inbox_send_router)
app.include_router(lead_twilio_webhook_router)
app.include_router(lead_website_chat_router)
app.include_router(lead_intake_router)
app.include_router(lead_gmail_send_router)
app.include_router(lead_exotel_webhook_router)
app.include_router(lead_jobs_router)
app.include_router(lead_agent_reads_router)
app.include_router(lead_agent_actions_router)
app.include_router(lead_agent_forecast_router)
app.include_router(lead_agent_edify_router)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    # Validation errors must never reflect passwords or uploaded data.
    return JSONResponse(status_code=422, content={'detail': 'Invalid request data',
        'errors': [{'loc': list(error['loc']), 'msg': error['msg']} for error in exc.errors()]})


@app.middleware('http')
async def private_responses(request: Request, call_next):
    path = request.url.path.rstrip('/')
    lead_workspace_route = (
        (request.method == 'GET' and path == '/api/lead-management/leads')
        or (request.method in ('GET', 'POST') and path == '/api/lead-management/tasks')
        or (request.method == 'PATCH' and re.fullmatch(r'/api/lead-management/tasks/[0-9a-fA-F-]{36}', path))
    )
    # Keep Lead Management limited to Leads and its integrations.
    # The separate LMS fees/dues CRM retains its own admin authorization.
    if ((path == '/api/lead-management' or path.startswith('/api/lead-management/'))
            and not lead_workspace_route
            and path not in ('/api/lead-management/identity', '/api/lead-management/lms-attendance',
                             '/api/lead-management/dashboard-alerts',
                             '/api/lead-management/leads/intake', '/api/lead-management/webhooks/twilio',
                             '/api/lead-management/webhooks/interakt', '/api/lead-management/webhooks/meta',
                             '/api/lead-management/cron/gmail', '/api/lead-management/integrations/interakt',
                             '/api/lead-management/auth/google/authorize-url', '/api/lead-management/auth/google/callback',
                             '/api/lead-management/auth/google/status', '/api/lead-management/auth/google/disconnect')):
        return JSONResponse(status_code=403, content={'detail': 'This CRM module is not available. Use Leads.'},
                            headers={'Cache-Control': 'no-store'})
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@app.exception_handler(OperationalError)
@app.exception_handler(SAOperationalError)
@app.exception_handler(SATimeoutError)
async def unavailable(request: Request, exc: Exception):
    return JSONResponse(status_code=503, content={'detail': 'Database temporarily unavailable'})


@app.get('/health/live', tags=['Health'])
def live():
    return {'status': 'ok', 'service': 'backend-beta'}


@app.get('/api/me', tags=['Identity'])
def me(principal: Annotated[Principal, Depends(authenticate)]):
    return {'sub': principal.subject, 'permissions': sorted(principal.permissions)}
