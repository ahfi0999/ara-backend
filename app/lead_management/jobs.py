"""Explicit scheduler entry points. No job runs without the scheduler secret."""
import hmac
import re
from time import monotonic
from fastapi import APIRouter,BackgroundTasks,Depends,HTTPException,Request
from sqlalchemy import text
from ..lead_connection_store import get_settings
from .database import default_tenant,tenant_session
from .parties import scan
from .campaign_worker import dispatch
from .gmail_sync import sync as gmail_sync


def scheduler(request:Request):
    secret=get_settings().cron_secret.strip()
    if not secret:raise HTTPException(503,'Scheduler is not configured')
    match=re.fullmatch(r'Bearer\s+(.+)',request.headers.get('authorization',''),re.I)
    if not match or not hmac.compare_digest(match[1].strip().encode(),secret.encode()):raise HTTPException(401,'Unauthorized')


router=APIRouter(prefix='/api/lead-management/cron',tags=['Lead Management scheduled jobs'],dependencies=[Depends(scheduler)])


def dedup():
    start=monotonic();tenant=default_tenant()
    with tenant_session(tenant) as session:
        locked=session.scalar(text('SELECT pg_try_advisory_xact_lock(hashtext(:tenant),7093)'),dict(tenant=tenant))
        result=scan(session,tenant) if locked else dict(skipped='already_running')
    return dict(ok=True,ms=round((monotonic()-start)*1000),**result)


def gmail(background_tasks:BackgroundTasks):
    if not get_settings().google_client_id or not get_settings().google_client_secret:raise HTTPException(503,'Gmail is not configured')
    background_tasks.add_task(gmail_sync)
    return dict(ok=True,accepted=True)


for method in ('GET','POST'):
    router.add_api_route('/dedup',dedup,methods=[method],operation_id='cron_dedup_'+method.lower())
    router.add_api_route('/campaigns',dispatch,methods=[method],operation_id='cron_campaigns_'+method.lower())
    router.add_api_route('/gmail',gmail,methods=[method],operation_id='cron_gmail_'+method.lower())
