from contextlib import asynccontextmanager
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
from .zoom_api import router as zoom_router
from .zoom_webhook import router as zoom_webhook_router
from .zoom_attendance import router as zoom_attendance_router
from .ai_helper import router as ai_helper_router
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


from .trainee_management import router as trainee_management_router
from .batch_workflow import router as batch_workflow_router
from .admin_activity import router as admin_activity_router
from .assignment_warnings import router as assignment_warnings_router
from .dashboard_alerts import router as dashboard_alerts_router

app = FastAPI(title='ARA Solutions LMS API', version='0.1.0', lifespan=lifespan)
app.include_router(trainee_management_router)
app.include_router(batch_workflow_router)
from .trainer_workspace import router as trainer_workspace_router
app.include_router(trainer_workspace_router)
from .class_recordings import router as class_recordings_router
app.include_router(class_recordings_router)
from .vimeo_settings import router as vimeo_settings_router
app.include_router(vimeo_settings_router)
from .ai_provider import router as ai_provider_router
app.include_router(ai_provider_router)
from .topic_suggestions import router as topic_suggestions_router
app.include_router(topic_suggestions_router)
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
app.include_router(zoom_router)
app.include_router(zoom_webhook_router)
app.include_router(zoom_attendance_router)
app.include_router(ai_helper_router)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    # Validation errors must never reflect passwords or uploaded data.
    return JSONResponse(status_code=422, content={'detail': 'Invalid request data',
        'errors': [{'loc': list(error['loc']), 'msg': error['msg']} for error in exc.errors()]})


@app.middleware('http')
async def private_responses(request: Request, call_next):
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
