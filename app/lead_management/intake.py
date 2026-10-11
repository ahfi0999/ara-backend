"""Public website lead intake using the existing server-to-server shared key."""
import json
from urllib.parse import urlsplit

from fastapi import APIRouter,HTTPException,Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import text

from .database import tenant_session,default_tenant
from .lead_create import initials
from .lead_edit import compose_phone,sync_contact
from .notifications import emit_event
from .triggers import evaluate_triggers
from .website_chat import authorized,allow,json_body,create_session

router=APIRouter(prefix='/api/lead-management/leads',tags=['Lead Management intake'])


class IntakeBody(BaseModel):
    model_config=ConfigDict(str_strip_whitespace=True)
    name:str=Field(min_length=1,max_length=1000)
    email:str|None=Field(default=None,max_length=1000)
    phone:str|None=Field(default=None,max_length=100)
    phoneCountryCode:str|None=Field(default=None,max_length=20)
    source:str=Field(default='web',max_length=1000)
    sourceLabel:str=Field(default='Website form',max_length=1000)
    notes:str|None=Field(default=None,max_length=200000)
    pageUrl:str|None=None
    sourceUrl:str|None=None
    leadType:str=Field(default='',max_length=100)
    metadata:dict=Field(default_factory=dict)


def source_url(value):
    if not value or len(value)>2048:return None
    try:
        parsed=urlsplit(value)
        return value if parsed.scheme in ('http','https') and parsed.hostname and not parsed.username and not parsed.password else None
    except ValueError:return None


def capture(body,ip):
    tenant=default_tenant();source=body.source or 'web';label=body.sourceLabel or 'Website form';url=source_url(body.pageUrl or body.sourceUrl)
    with tenant_session(tenant) as session:
        params=dict(tenant=tenant)
        actor=session.scalar(text('SELECT id FROM party WHERE tenant_id=:tenant AND is_system=true LIMIT 1'),params)
        if not actor:raise HTTPException(503,'System actor is not configured')
        advisor=session.scalar(text("SELECT party_id FROM app_user WHERE tenant_id=:tenant AND role='admin' AND active=true ORDER BY created_at LIMIT 1"),params)
        party=session.scalar(text('''INSERT INTO party(tenant_id,kind,name,email,phone,phone_country_code,identifiers,attributes)
            VALUES (:tenant,'person',:name,:email,:phone,:cc,CAST(:identifiers AS jsonb),CAST(:attributes AS jsonb)) RETURNING id'''),
            dict(params,name=body.name,email=body.email or None,phone=body.phone or None,cc=body.phoneCountryCode,identifiers=json.dumps(dict(source=source)),attributes=json.dumps(dict(initials=initials(body.name)))))
        params.update(party=party,advisor=advisor,source=source,label=label,url=url,notes=body.notes,initials=initials(body.name))
        session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'lead')"),params)
        number='LEAD-'+str(session.scalar(text("SELECT nextval('seq_lead')")))
        work=session.scalar(text('''INSERT INTO work_item(tenant_id,number,type,party_id,assignee_id,state,priority,attributes)
            VALUES (:tenant,:number,'lead',:party,:advisor,'open',3,CAST(:attributes AS jsonb)) RETURNING id'''),
            dict(params,number=number,attributes=json.dumps(dict(source=source,sourceLabel=label,sourceUrl=url))))
        session.execute(text('''INSERT INTO lead(work_item_id,tenant_id,source,source_label,source_url,score,rating,stage,stage_label,heat,advisor_id,avatar,initials,description,nba_label,nba_icon)
            VALUES (:work,:tenant,:source,:label,:url,50,'new lead','new','New inbound','warm',:advisor,'blue',:initials,:notes,'Reach out today','send')'''),dict(params,work=work))
        for channel in ('whatsapp','sms','email'):
            session.execute(text('''INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source) VALUES (:tenant,:party,:channel,true,:origin)'''),dict(params,channel=channel,origin='web_form:'+source))
        sync_contact(session,params,'email',body.email)
        sync_contact(session,params,'phone',compose_phone(body.phoneCountryCode,body.phone))
        session.execute(text('''INSERT INTO activity(tenant_id,work_item_id,party_id,actor_type,actor_party_id,actor_name,verb,detail,tag,payload)
            VALUES (:tenant,:work,:party,'system',:actor,'System','Lead captured',:detail,'auto',CAST(:payload AS jsonb))'''),
            dict(params,work=work,actor=actor,detail='New lead via '+label+': '+body.name,payload=json.dumps(dict(when='Just now',quote=body.notes,source=source,sourceUrl=url,ip=ip))))
        try:
            with session.begin_nested():evaluate_triggers(session,tenant,dict(type='lead.created',partyId=str(party),workItemId=str(work),source=source))
        except Exception:pass
        chat=None
        if body.leadType=='ai_advisor':
            question=body.metadata.get('advisorQuestion');recommendation=body.metadata.get('advisorRecommendation')
            chat=create_session(session,tenant,party,advisor,question if isinstance(question,str) else None,recommendation if isinstance(recommendation,str) else None)
    emit_event(tenant,'lead.created',dict(leadId=str(work),number=number,name=body.name,email=body.email,phone=body.phone,city=None,program=None,
        source=source,sourceLabel=label,advisorName=None,stage='new',score=50,heat='warm',rating='new lead'))
    return dict(ok=True,number=number,**(dict(webChat=chat) if chat else {}))


@router.post('/intake')
async def intake(request:Request):
    if not authorized(request):return dict(ok=True)
    ip=request.client.host if request.client else 'unknown'
    if not allow('intake:'+ip,10):return dict(ok=True)
    data=await json_body(request)
    if data.get('company'):return dict(ok=True)
    try:body=IntakeBody.model_validate(data)
    except ValueError:raise HTTPException(400,'Name and a valid email or phone are required') from None
    if not body.email and not body.phone:raise HTTPException(400,'Name and at least one of email or phone are required')
    try:return await run_in_threadpool(capture,body,ip)
    except Exception:return dict(ok=True)
