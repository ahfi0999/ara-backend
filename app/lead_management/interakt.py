"""Existing Interakt configuration and contact sync; provider calls stay outside transactions."""
from pathlib import Path
from uuid import UUID
import httpx
from fastapi import APIRouter,HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel,ConfigDict,Field,StrictBool
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .notes import activity

router=APIRouter(prefix='/api/lead-management',tags=['Lead Management Interakt'])
SELECT=Path(__file__).with_name('interakt_leads.sql').read_text(encoding='utf-8')
TRACK_URL='https://api.interakt.ai/v1/public/track/users/'


def build_payload(lead):
    phone=(lead.get('phone') or '').strip()
    if not phone:return None
    mapping={'name':'name','email':'email','city':'city','program':'program','stack':'stack','rating':'rating',
        'lead_status':'leadStatus','delivery_mode':'deliveryMode','deal_value':'value','advisor':'advisorName',
        'due_date':'dueDate','next_followup':'nextFollowupAt','lead_score':'score','crm_lead_no':'number'}
    traits={key:lead.get(source) for key,source in mapping.items()}
    traits.update(source=lead.get('sourceLabel') if lead.get('sourceLabel') is not None else lead.get('source'),
        stage=lead.get('stageLabel') if lead.get('stageLabel') is not None else lead.get('stage'))
    for key,source in [('fee_paid','feePaid'),('fee_due','feeDue')]:
        value=lead.get(source)
        if value is not None and value!='':traits[key]=float(value)
    result={'phoneNumber':phone,'countryCode':(lead.get('phoneCountryCode') or '+91').strip(),
        'traits':jsonable_encoder({key:value for key,value in traits.items() if value is not None and value!=''}),
        'tags':['lead']+[str(lead[key]).lower() for key in ('rating','source') if lead.get(key)]}
    if lead.get('number'):result['userId']=lead['number']
    return result


def sync_lead(key,lead):
    payload=build_payload(lead)
    if payload is None:return dict(status='skipped',number=lead['number'],reason='no phone number')
    try:
        with httpx.Client(timeout=5,follow_redirects=False) as client:
            response=client.post(TRACK_URL,headers={'Authorization':'Basic '+key},json=payload)
        if not response.is_success:return dict(status='failed',number=lead['number'],error=f'Interakt returned HTTP {response.status_code}')
        return dict(status='synced',number=lead['number'])
    except httpx.HTTPError:
        return dict(status='failed',number=lead['number'],error='Interakt request failed or timed out')


def account_key(session,user):
    key=session.scalar(text('SELECT api_key FROM interakt_account WHERE tenant_id=:tenant AND enabled=true LIMIT 1'),dict(tenant=user.tenant_id))
    if not key:raise HTTPException(400,'Interakt is not configured. Add the API key in Settings → Integrations.')
    return key


def save_results(user,key,leads,outcomes):
    with tenant_session(user.tenant_id) as session:
        for lead,outcome in zip(leads,outcomes):
            # A concurrent permanent deletion must not leave orphan activity.
            if not session.scalar(text('SELECT id FROM work_item WHERE tenant_id=:tenant AND id=:id FOR KEY SHARE'),dict(tenant=user.tenant_id,id=lead['wiId'])):continue
            detail='Lead details pushed to Interakt' if outcome['status']=='synced' else 'Skipped — '+outcome['reason'] if outcome['status']=='skipped' else 'Failed — '+outcome['error']
            activity(session,user,{'id':lead['wiId'],'party_id':lead['partyId']},'Synced to Interakt',detail,{'when':'Just now','kind':'interakt','status':outcome['status']})
        if any(outcome['status']=='synced' for outcome in outcomes):
            # Do not stamp a newly replaced/disabled account for an old request.
            session.execute(text('UPDATE interakt_account SET last_sync_at=now() WHERE tenant_id=:tenant AND api_key=:key AND enabled=true'),dict(tenant=user.tenant_id,key=key))


@router.post('/leads/{reference}/sync-interakt')
def sync_one(reference:str,user:LeadAdmin):
    try:value,column=UUID(reference),'id'
    except ValueError:value,column=reference,'number'
    with tenant_session(user.tenant_id) as session:
        key=account_key(session,user)
        lead=session.execute(text(SELECT.replace('{condition}',f'wi.{column}=:value')),dict(tenant=user.tenant_id,value=value)).mappings().first()
        if not lead:raise HTTPException(404,'Lead not found')
        lead=dict(lead)
    outcome=sync_lead(key,lead)
    save_results(user,key,[lead],[outcome])
    if outcome['status']=='failed':return JSONResponse({'error':outcome['error'],'outcome':outcome},status_code=502)
    return {'outcome':outcome}


class SyncBody(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    ids:list[str]=Field(min_length=1,max_length=200)


@router.post('/leads/sync-interakt')
def sync_many(body:SyncBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        key=account_key(session,user)
        leads=[dict(row) for row in session.execute(text(SELECT.replace('{condition}','(wi.id::text=ANY(:ids) OR wi.number=ANY(:ids))')),dict(tenant=user.tenant_id,ids=body.ids)).mappings()]
    outcomes=[sync_lead(key,lead) for lead in leads]
    save_results(user,key,leads,outcomes)
    return {**{key:sum(outcome['status']==key for outcome in outcomes) for key in ('synced','skipped','failed')},'results':outcomes}


@router.get('/integrations/interakt')
def configuration(user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        row=session.execute(text('SELECT api_key,enabled,last_sync_at FROM interakt_account WHERE tenant_id=:tenant LIMIT 1'),dict(tenant=user.tenant_id)).mappings().first()
        key=row['api_key'] if row else None
        masked=None if not key else '••••' if len(key)<=8 else key[:4]+'••••'+key[-4:]
        return dict(configured=bool(key),enabled=row['enabled'] if row else True,keyMasked=masked,lastSyncAt=row['last_sync_at'] if row else None)


class ConfigBody(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    apiKey:str|None=Field(default=None,max_length=10000)
    enabled:StrictBool=True


@router.put('/integrations/interakt')
def configure(body:ConfigBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params=dict(tenant=user.tenant_id,key=body.apiKey or None,enabled=body.enabled)
        session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:lock,7301))'),{'lock':user.tenant_id+':interakt'})
        existing=session.scalar(text('SELECT id FROM interakt_account WHERE tenant_id=:tenant LIMIT 1 FOR UPDATE'),params)
        if existing:
            sets=[]
            if 'apiKey' in body.model_fields_set:sets.append('api_key=:key')
            if 'enabled' in body.model_fields_set:sets.append('enabled=:enabled')
            if sets:session.execute(text('UPDATE interakt_account SET '+','.join(sets)+',updated_at=now() WHERE tenant_id=:tenant AND id=:id'),dict(**params,id=existing))
        else:session.execute(text('INSERT INTO interakt_account(tenant_id,api_key,enabled) VALUES (:tenant,:key,:enabled)'),params)
    return {'ok':True}
