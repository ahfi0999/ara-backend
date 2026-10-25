"""Public website lead intake using the existing server-to-server shared key."""
from urllib.parse import urlsplit

from fastapi import APIRouter,HTTPException,Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import text

from .database import tenant_session,default_tenant
from .lead_edit import compose_phone
from .website_chat import authorized,allow,json_body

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
    from types import SimpleNamespace
    from ..simple_leads import LeadBody, source_group
    from ..lead_capture import ensure_lead
    from .gmail_send import target_for_email
    from .inbox_send import target_for_phone
    contact=LeadBody(name=body.name,email=body.email or '',phone=compose_phone(body.phoneCountryCode,body.phone) or '')
    tenant=default_tenant()
    with tenant_session(tenant) as session:
        user=SimpleNamespace(tenant_id=tenant,user_id=None)
        # Match either contact identifier, and refuse to silently merge two people.
        candidates=session.execute(text(r"""SELECT DISTINCT p.id AS party_id FROM party p
            WHERE p.tenant_id=:tenant AND p.merged_into_party_id IS NULL AND (
              (:email<>'' AND (lower(p.email)=:email OR EXISTS(SELECT 1 FROM contact_point cp
                WHERE cp.tenant_id=:tenant AND cp.party_id=p.id AND cp.kind='email' AND lower(cp.value)=:email AND cp.valid_to IS NULL)))
              OR (:phone<>'' AND (regexp_replace(COALESCE(p.phone,''),'\D','','g')=:digits
                OR regexp_replace(COALESCE(p.phone_country_code,''),'\D','','g')||regexp_replace(COALESCE(p.phone,''),'\D','','g')=:digits
                OR EXISTS(SELECT 1 FROM contact_point cp WHERE cp.tenant_id=:tenant AND cp.party_id=p.id AND cp.kind IN ('phone','whatsapp') AND cp.value=:phone AND cp.valid_to IS NULL))))"""),
            dict(tenant=tenant,email=contact.email,phone=contact.phone,digits=''.join(c for c in contact.phone if c.isdigit()))).mappings().all()
        if len(candidates)>1:raise HTTPException(409,'Email and phone match different contacts; review them before importing')
        target=dict(candidates[0]) if candidates else (target_for_email(session,user,contact.email) if contact.email else target_for_phone(session,user,contact.phone))
        params=dict(tenant=tenant,party=target['party_id'],name=contact.name,email=contact.email or None,phone=contact.phone or None)
        # Only fill missing contact data; incoming forms cannot overwrite a known profile.
        session.execute(text("UPDATE party SET name=CASE WHEN name LIKE 'Unknown %' OR name=email THEN :name ELSE name END,email=COALESCE(email,:email),phone=COALESCE(phone,:phone) WHERE tenant_id=:tenant AND id=:party"),params)
        source='Website' if body.source.lower() in ('web','website','website_form') else source_group(body.source)
        result=ensure_lead(session,tenant,target['party_id'],source,body.notes or '')
        if result['created']:
            session.execute(text('UPDATE lead SET source_url=:url WHERE tenant_id=:tenant AND work_item_id=:work'),
                dict(tenant=tenant,work=result['id'],url=source_url(body.pageUrl or body.sourceUrl)))
    return dict(ok=True,id=str(result['id']),number=result['number'],alreadyLead=not result['created'])


@router.post('/intake')
async def intake(request:Request):
    if not authorized(request):raise HTTPException(401,'Invalid intake key')
    ip=request.client.host if request.client else 'unknown'
    if not allow('intake:'+ip,10):raise HTTPException(429,'Too many intake requests')
    data=await json_body(request)
    if data.get('company'):return dict(ok=True)
    try:body=IntakeBody.model_validate(data)
    except ValueError:raise HTTPException(400,'Name and a valid email or phone are required') from None
    if not body.email and not body.phone:raise HTTPException(400,'Name and at least one of email or phone are required')
    try:return await run_in_threadpool(capture,body,ip)
    except ValueError:raise HTTPException(400,'Provide a valid name and email or phone') from None
