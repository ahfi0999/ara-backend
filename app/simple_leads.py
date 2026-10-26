"""Small, tenant-scoped lead workspace. No CRM messaging or agent side effects."""
import re
from typing import Annotated, Literal
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import text
from .auth import Principal, require_permission
from .orm import unit_of_work
from .lead_conversion import enroll_lead
from .lead_management.database import tenant_session
from .lead_management.identity import LeadAdmin
from .lead_management.lead_edit import sync_contact, compose_phone
from .lead_management.notes import activity

router = APIRouter(prefix='/api/lms/leads', tags=['Leads'])
SOURCES = ('Website', 'Email', 'Phone', 'WhatsApp', 'Facebook', 'Other')


@router.get('/integrations')
def integrations(user: LeadAdmin):
    from .lead_connection_store import get_settings
    from .lead_management.provider_oauth import config
    cfg=get_settings()
    google_ready=True
    try: config('google')
    except HTTPException: google_ready=False
    with tenant_session(user.tenant_id) as session:
        shared=session.scalar(text('SELECT count(*) FROM gmail_account WHERE tenant_id=:tenant AND is_shared AND revoked_at IS NULL'), {'tenant':user.tenant_id})
    return {
        'website': {'configured':bool(cfg.intake_api_key.strip())},
        'whatsapp': {'configured':all(value.strip() for value in (cfg.twilio_account_sid,cfg.twilio_auth_token,cfg.twilio_whatsapp_from,cfg.twilio_webhook_url)), 'provider':'Twilio'},
        'email': {'configured':google_ready,'connected':bool(shared),'capturesNewContacts':cfg.gmail_sync_mode=='all','schedulerConfigured':bool(cfg.cron_secret.strip())},
        'interakt': {'configured':bool(cfg.interakt_webhook_secret.strip()),'inboundSupported':True},
        'meta': {'configured':all((cfg.meta_app_secret, cfg.meta_verify_token, cfg.meta_whatsapp_business_account_id, cfg.meta_whatsapp_phone_number_id))},
        'facebook': {'configured':all((cfg.meta_app_secret, cfg.meta_verify_token, cfg.meta_page_id, cfg.meta_page_access_token, cfg.meta_lead_form_ids, cfg.meta_graph_version)),'inboundSupported':True},
    }


def source_group(value):
    value = (value or '').strip().lower()
    if value in ('web', 'website', 'website_form'): return 'Website'
    if value in ('email', 'mail', 'gmail'): return 'Email'
    if value in ('phone', 'call', 'telephone', 'inbound_call', 'outbound_call'): return 'Phone'
    if value in ('whatsapp', 'wa', 'interakt'): return 'WhatsApp'
    if value in ('facebook', 'fb', 'facebook_ads', 'facebook ads'): return 'Facebook'
    return 'Other'


LEADS = '''SELECT w.id,w.number,w.party_id,w.created_at AS "createdAt",
    p.name,p.email,p.phone,l.source,l.program,l.description,l.lead_status AS status,
    a.id AS "advisorId",a.name AS "advisorName"
    FROM work_item w JOIN lead l ON l.work_item_id=w.id AND l.tenant_id=w.tenant_id
    JOIN party p ON p.id=w.party_id AND p.tenant_id=w.tenant_id
    LEFT JOIN app_user a ON a.party_id=l.advisor_id AND a.tenant_id=w.tenant_id
    WHERE w.tenant_id=:tenant AND w.type='lead' AND EXISTS
    (SELECT 1 FROM party_role r WHERE r.tenant_id=w.tenant_id AND r.party_id=p.id
     AND r.role='lead' AND r.valid_to IS NULL)'''


def load_lead(session, user, lead_id, lock=False):
    row = session.execute(text(LEADS + ' AND w.id=:id' + (' FOR UPDATE OF w,p,l' if lock else '')),
                          {'tenant': user.tenant_id, 'id': lead_id}).mappings().first()
    if not row: raise HTTPException(404, 'Lead not found')
    return dict(row)


def conversions(db, tenant):
    return {r['leadId']: dict(r) for r in db.execute(text('''SELECT c.*,u."traineeId"
        FROM "LeadConversion" c JOIN "User" u ON u.id=c."userId" WHERE c."tenantId"=:tenant'''),
        {'tenant': tenant}).mappings()}


@router.get('')
def workspace(user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        leads = [dict(r) for r in session.execute(text(LEADS + ' ORDER BY w.created_at DESC'), {'tenant': user.tenant_id}).mappings()]
        advisors = [dict(r) for r in session.execute(text('SELECT id,name FROM app_user WHERE tenant_id=:tenant AND active ORDER BY name'), {'tenant': user.tenant_id}).mappings()]
    with unit_of_work() as db:
        linked = conversions(db, user.tenant_id)
        courses = [dict(r) for r in db.execute(text('SELECT id,title FROM "TrainingProgram" WHERE NOT archived ORDER BY title')).mappings()]
        batches = [dict(r) for r in db.execute(text('''SELECT id,name,"trainingProgramId" FROM "TrainingBatch"
            WHERE status IN ('UPCOMING','RUNNING') ORDER BY name''')).mappings()]
    counts = {s: 0 for s in SOURCES}
    for lead in leads:
        lead['sourceGroup'] = source_group(lead['source'])
        counts[lead['sourceGroup']] += 1
        lead['conversion'] = linked.get(str(lead['id']))
        lead['status'] = 'enrolled' if lead['conversion'] else lead['status'] or 'new'
    return dict(leads=leads, metrics=dict(total=len(leads), sources=counts), courses=courses, batches=batches, advisors=advisors)


class LeadBody(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(default='', max_length=254)
    phone: str = Field(default='', max_length=30)
    source: Literal['Website','Email','Phone','WhatsApp','Facebook','Other'] = 'Other'
    program: str = Field(default='', max_length=500)
    status: Literal['new','contacted','interested','lost_lead'] = 'new'
    advisorId: UUID | None = None
    description: str = Field(default='', max_length=5000)

    @field_validator('email')
    @classmethod
    def email_valid(cls, value):
        if value and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', value):
            raise ValueError('Enter a valid email address')
        return value.lower()

    @field_validator('phone')
    @classmethod
    def phone_valid(cls, value):
        if value and not re.fullmatch(r'\+?[0-9 ()-]{6,30}', value):
            raise ValueError('Enter a valid phone number')
        return value

    @model_validator(mode='after')
    def contact_required(self):
        if not self.email and not self.phone:
            raise ValueError('Provide an email address or phone number')
        return self


def advisor_party(session, user, advisor_id):
    if not advisor_id: return None
    party = session.scalar(text('SELECT party_id FROM app_user WHERE tenant_id=:tenant AND id=:id AND active'),
                           {'tenant': user.tenant_id, 'id': advisor_id})
    if not party: raise HTTPException(422, 'Choose an active assigned person')
    return party


@router.post('', status_code=201)
def create(body: LeadBody, user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params = dict(body.model_dump(), tenant=user.tenant_id, advisor=advisor_party(session,user,body.advisorId))
        party = session.scalar(text('''INSERT INTO party(tenant_id,kind,name,email,phone,identifiers,attributes)
            VALUES (:tenant,'person',:name,NULLIF(:email,''),NULLIF(:phone,''),'{}'::jsonb,'{}'::jsonb) RETURNING id'''), params)
        params['party'] = party
        sync_contact(session, params, 'email', body.email or None)
        sync_contact(session, params, 'phone', compose_phone(None, body.phone))
        session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'lead')"), params)
        number = 'LEAD-' + str(session.scalar(text("SELECT nextval('seq_lead')")))
        params['number'] = number
        work = session.scalar(text('''INSERT INTO work_item(tenant_id,number,type,party_id,assignee_id,state)
            VALUES (:tenant,:number,'lead',:party,:advisor,'open') RETURNING id'''), params)
        params['work'] = work
        session.execute(text('''INSERT INTO lead(work_item_id,tenant_id,source,source_label,program,description,
            lead_status,stage,stage_label,rating,score,heat,advisor_id,initials,avatar)
            VALUES (:work,:tenant,:source,:source,:program,:description,:status,'new','New lead','new lead',0,'cold',:advisor,'','blue')'''), params)
        activity(session,user,{'id':work,'party_id':party},'Lead created',body.name,{'kind':'create','source':body.source})
    return {'id': str(work), 'number': number}


class EditLeadBody(LeadBody):
    # Historical statuses may be preserved, but cannot be assigned to other leads.
    status: str = Field(min_length=1, max_length=100)


@router.put('/{lead_id}')
def edit(lead_id: UUID, body: EditLeadBody, user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        lead = load_lead(session,user,lead_id,True)
        if body.status not in ('new', 'contacted', 'interested', 'lost_lead') and body.status != lead['status']:
            raise HTTPException(422, 'Choose a supported lead status. Use Enroll to convert a lead.')
        with unit_of_work() as db:
            if str(lead_id) in conversions(db,user.tenant_id):
                raise HTTPException(409, 'This lead is converted. Manage the trainee profile in the LMS.')
        params = dict(body.model_dump(),tenant=user.tenant_id,id=lead_id,party=lead['party_id'],advisor=advisor_party(session,user,body.advisorId))
        session.execute(text('UPDATE party SET name=:name,email=NULLIF(:email,\'\'),phone=NULLIF(:phone,\'\'),updated_at=now() WHERE tenant_id=:tenant AND id=:party'),params)
        # An unknown historical source remains intact when displayed as Other.
        params['source'] = lead['source'] if body.source == 'Other' and source_group(lead['source']) == 'Other' else body.source
        session.execute(text('''UPDATE lead SET source=:source,source_label=:source,program=:program,
            description=:description,lead_status=:status,advisor_id=:advisor WHERE tenant_id=:tenant AND work_item_id=:id'''),params)
        session.execute(text('UPDATE work_item SET assignee_id=:advisor WHERE tenant_id=:tenant AND id=:id'),params)
        sync_contact(session,params,'email',body.email or None)
        sync_contact(session,params,'phone',compose_phone(None,body.phone))
        activity(session,user,lead,'Lead updated',body.name,{'kind':'edit','fields':list(body.model_fields_set)})
    return {'ok': True}


@router.get('/{lead_id}/history')
def history(lead_id: UUID, user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        load_lead(session,user,lead_id)
        return [dict(r) for r in session.execute(text('''SELECT verb,detail,ts FROM activity
            WHERE tenant_id=:tenant AND work_item_id=:id ORDER BY ts DESC LIMIT 30'''),
            {'tenant':user.tenant_id,'id':lead_id}).mappings()]


class ConvertBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    trainingProgramId: int = Field(gt=0)
    trainingBatchId: int = Field(gt=0)
    confirmed: Literal[True]


class PipelineBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    heat: Literal['cold', 'warm', 'hot']
    leadStatus: Literal['new', 'contacted', 'interested', 'interested_in_demo', 'lost_lead']


@router.patch('/{lead_id}/pipeline')
def update_pipeline(lead_id: UUID, body: PipelineBody, user: LeadAdmin):
    from .lead_management.lead_edit import LeadPatch, perform_edit
    with tenant_session(user.tenant_id) as session:
        lead = load_lead(session, user, lead_id, True)
        with unit_of_work() as db:
            converted = str(lead_id) in conversions(db, user.tenant_id)
        if converted or lead['status'] == 'enrolled':
            raise HTTPException(409, 'This lead is enrolled. Manage the trainee in the LMS.')
        # Only interest and contact progress; enrollment and fees keep their own workflow.
        return perform_edit(session, str(lead_id), LeadPatch(**body.model_dump()), user)


@router.post('/{lead_id}/convert')
def convert(lead_id: UUID, body: ConvertBody, user: LeadAdmin,
            principal: Annotated[Principal,Depends(require_permission('admin:dashboards'))]):
    with tenant_session(user.tenant_id) as session:
        lead = load_lead(session,user,lead_id,True)
        receipt = enroll_lead(lead,user.tenant_id,body.trainingProgramId,body.trainingBatchId,principal)
        if lead['status'] != 'enrolled':
            session.execute(text("UPDATE lead SET lead_status='enrolled',rating='enrolled',stage='won',stage_label='Enrolled' WHERE tenant_id=:tenant AND work_item_id=:id"), {'tenant':user.tenant_id,'id':lead_id})
            session.execute(text("UPDATE work_item SET state='closed_won' WHERE tenant_id=:tenant AND id=:id"), {'tenant':user.tenant_id,'id':lead_id})
            activity(session,user,lead,'Converted to trainee',f"LMS enrollment {receipt['enrollmentId']}",{'kind':'lms_conversion','enrollmentId':receipt['enrollmentId']})
    return {'ok': True, 'message': 'Trainee linked and enrolled. New users can use Forgot password on the sign-in page.', 'conversion': receipt}
