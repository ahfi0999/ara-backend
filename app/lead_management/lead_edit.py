"""Lead edits, canonical contact updates, audit diffs and campaign trigger queueing."""
import logging
import re
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .notes import find_lead, activity
from .triggers import evaluate_triggers

router = APIRouter(prefix='/api/lead-management/leads', tags=['Lead Management edits'])
STAGES = {'new': 'New inbound', 'qual': 'Qualified', 'demo': 'Demo / Trial', 'neg': 'Negotiation', 'won': 'Enrolled'}
STATUS = {'new','contacted','interested','demo_attended','visiting','payment_link_sent','enrolled','lost_lead','visited','interested_in_demo','advance_talk_with_trainer','unqualified'}
PARTY_FIELDS = {'name':'name','email':'email','phone':'phone','phoneCountryCode':'phone_country_code','city':'city'}
LEAD_FIELDS = {key: re.sub(r'(?<!^)(?=[A-Z])','_',key).lower() for key in (
    'value','timeZone','deliveryMode','leadStatus','source','sourceLabel','score','heat','rating','stage',
    'nbaLabel','nbaIcon','description','feePaid','feeDue','dueDate','registeredDate','nextFollowupAt',
    'demoAttendedAt','visitedDate','visitingDate','paymentProofUrl')}


class LeadPatch(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, coerce_numbers_to_str=True)
    name: str | None = Field(default=None, min_length=1, max_length=1000)
    email: str | None = Field(default=None, max_length=1000)
    phone: str | None = Field(default=None, max_length=100)
    phoneCountryCode: str | None = None
    city: str | None = Field(default=None, max_length=1000)
    value: str | None = Field(default=None, max_length=100)
    timeZone: str | None = Field(default=None, max_length=100)
    deliveryMode: Literal['online','classroom','hybrid'] | None = None
    leadStatus: str | None = None
    source: str | None = Field(default=None, max_length=1000)
    sourceLabel: str | None = Field(default=None, max_length=1000)
    score: int | None = Field(default=None, ge=0, le=100)
    heat: Literal['hot','warm','cold'] | None = None
    rating: Literal['new lead','attempted','cold','lukewarm','warm','hot','superhot','enrolled'] | None = None
    stage: Literal['new','qual','demo','neg','won'] | None = None
    nbaLabel: str | None = Field(default=None, max_length=4000)
    nbaIcon: str | None = Field(default=None, max_length=1000)
    advisorId: UUID | None = None
    programId: UUID | None = None
    description: str | None = Field(default=None, max_length=200000)
    feePaid: Decimal | None = Field(default=None, allow_inf_nan=False)
    feeDue: Decimal | None = Field(default=None, allow_inf_nan=False)
    dueDate: date | None = None
    registeredDate: date | None = None
    nextFollowupAt: date | None = None
    demoAttendedAt: date | None = None
    visitedDate: date | None = None
    visitingDate: date | None = None
    paymentProofUrl: str | None = Field(default=None, max_length=4000)

    @model_validator(mode='before')
    @classmethod
    def normalize(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        for key, value in data.items():
            if isinstance(value, str) and not value.strip():
                data[key] = None
        if data.get('deliveryMode'):
            mode = str(data['deliveryMode']).strip().lower()
            data['deliveryMode'] = 'classroom' if mode == 'offline' else mode
        if data.get('leadStatus'):
            data['leadStatus'] = re.sub(r'[\s-]+','_',str(data['leadStatus']).strip().lower())
        for field in ('name','score','stage','heat','rating'):
            if field in data and data[field] is None:
                raise ValueError(field + ' cannot be empty')
        return data

    @field_validator('value')
    @classmethod
    def quoted_price(cls, value):
        if value is not None and not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?',value):
            raise ValueError('Price quoted must be a number')
        return value

    @field_validator('leadStatus')
    @classmethod
    def status(cls, value):
        if value is not None and value not in STATUS:
            raise ValueError('Invalid lead status')
        return value

    @field_validator('phoneCountryCode')
    @classmethod
    def country_code(cls, value):
        if value is None:
            return value
        if not re.fullmatch(r'\+?[0-9]{1,4}',value):
            raise ValueError('Invalid phone country code')
        return '+' + value.lstrip('+')


def compose_phone(cc, phone):
    raw = (phone or '').strip()
    digits = re.sub(r'[^0-9]', '', raw)
    prefix = re.sub(r'[^0-9]', '', cc or '')
    if not digits:
        return None
    if raw.startswith('+'):
        result = digits
    elif prefix:
        result = digits if digits.startswith(prefix) and len(digits)-len(prefix)>=9 else prefix+digits
    elif len(digits)==10 and digits[0] in '6789':
        result = '91'+digits
    else:
        return None
    return '+'+result if 8<=len(result)<=15 else None


def sync_contact(session, params, kind, value):
    params = {**params, 'kind':kind, 'value':value}
    if value:
        session.execute(text('''INSERT INTO contact_point(tenant_id,party_id,kind,value,label,is_primary)
            VALUES (:tenant,:party,:kind,:value,'primary',true)
            ON CONFLICT(tenant_id,party_id,kind) WHERE is_primary
            DO UPDATE SET value=EXCLUDED.value,valid_to=NULL,updated_at=NOW()'''),params)
    else:
        session.execute(text('''UPDATE contact_point SET valid_to=CURRENT_DATE,is_primary=false,updated_at=NOW()
            WHERE tenant_id=:tenant AND party_id=:party AND kind=:kind AND is_primary=true'''),params)


def display(value):
    if value is None or value == '':
        return 'â€”'
    compact = re.sub(r'\s+', ' ', str(value)).strip()
    return compact[:80] + ('â€¦' if len(compact)>80 else '')


def perform_edit(session, reference, body, user, *, bulk=False):
    values = body.model_dump(exclude_unset=True)
    lead = find_lead(session,user,reference)
    params = {'tenant':user.tenant_id,'party':lead['party_id'],'work':lead['id']}
    party = session.execute(text('SELECT * FROM party WHERE tenant_id=:tenant AND id=:party FOR UPDATE'),params).mappings().first()
    before = session.execute(text('SELECT * FROM lead WHERE tenant_id=:tenant AND work_item_id=:work FOR UPDATE'),params).mappings().first()
    if not party or not before:
        raise HTTPException(404,'Lead not found')
    party_updates = {column:values[key] for key,column in PARTY_FIELDS.items() if key in values}
    updates = {column:values[key] for key,column in LEAD_FIELDS.items() if key in values}
    if 'score' in values and 'heat' not in values:
        updates['heat'] = 'hot' if values['score']>=75 else 'warm' if values['score']>=45 else 'cold'
    if 'stage' in values:
        updates['stage_label'] = STAGES[values['stage']]
    resolved = {}
    for key,table,id_column,name_column in [('programId','program','program_id','program'),('advisorId','app_user','advisor_id',None)]:
        if key not in values:
            continue
        selected = None
        if values[key]:
            selected = session.execute(text(f'SELECT * FROM {table} WHERE tenant_id=:tenant AND id=:selected'),
                                       {**params,'selected':values[key]}).mappings().first()
            if not selected:
                raise HTTPException(404,'Program not found' if key=='programId' else 'Advisor not found')
        updates[id_column] = selected['id' if key=='programId' else 'party_id'] if selected else None
        resolved[key] = selected['name'] if selected else None
        if name_column:
            updates[name_column] = resolved[key]
    for table,changes,where in [('party',party_updates,'id=:party'),('lead',updates,'work_item_id=:work')]:
        if changes:
            # Column names originate solely from the static maps above.
            assignments = ','.join(f'{column}=:set_{column}' for column in changes)
            session.execute(text(f'UPDATE {table} SET {assignments} WHERE tenant_id=:tenant AND {where}'),
                            {**params,**{'set_'+key:value for key,value in changes.items()}})
    if 'email' in values:
        sync_contact(session,params,'email',values['email'])
    if 'phone' in values or 'phoneCountryCode' in values:
        sync_contact(session,params,'phone',compose_phone(party_updates.get('phone_country_code',party['phone_country_code']),party_updates.get('phone',party['phone'])))
    diffs=[]
    def record(field,old,new):
        if old!=new:
                diffs.append({'field':field,'from':jsonable_encoder(old,custom_encoder={Decimal:str}),'to':jsonable_encoder(new,custom_encoder={Decimal:str})})
    for key,column in PARTY_FIELDS.items():
        if column in party_updates:record(key,party[column],party_updates[column])
    for key,column in LEAD_FIELDS.items():
        if column in updates:record(key,before[column],updates[column])
    for key,column,table in [('programId','program_id','program'),('advisorId','advisor_id','app_user')]:
        if column in updates and before[column]!=updates[column]:
            old_name = session.scalar(text(f'SELECT name FROM {table} WHERE tenant_id=:tenant AND {"id" if key=="programId" else "party_id"}=:old LIMIT 1'),{**params,'old':before[column]}) if before[column] else None
            record('program' if key=='programId' else 'advisor',old_name,resolved[key])
    if diffs:
        detail='\n'.join(f"{re.sub(r'(?<!^)(?=[A-Z])',' ',change['field']).capitalize()}: {display(change['from'])} â†’ {display(change['to'])}" for change in diffs)
        activity(session,user,lead,'Bulk edit' if bulk else 'Edit',detail,{'when':'Just now','quote':None,'fields':[d['field'] for d in diffs],'changes':diffs,'byUserId':user.user_id,**({'kind':'bulk-edit','patch':body.model_dump(mode='json',exclude_unset=True)} if bulk else {})})
    changes=[d for d in diffs if d['field'] in ('stage','rating')]
    if changes and not bulk:
        try:
            with session.begin_nested():
                for change in changes:
                    evaluate_triggers(session,user.tenant_id,{'type':f"lead.{change['field']}_changed",'partyId':str(lead['party_id']),
                        'workItemId':str(lead['id']),'from':change['from'],'to':change['to']})
        except Exception:
            logging.getLogger(__name__).warning('Lead campaign trigger queueing failed; lead edit preserved')
    result=session.execute(text('''SELECT wi.id,wi.number,p.name,l.score,l.heat,l.stage,l.stage_label AS "stageLabel"
        FROM work_item wi JOIN party p ON p.id=wi.party_id JOIN lead l ON l.work_item_id=wi.id
        WHERE wi.tenant_id=:tenant AND wi.id=:work'''),params).mappings().one()
    return {'ok':True,'lead':dict(result)}


@router.patch('/{reference}')
def edit_lead(reference: str, body: LeadPatch, user: LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        return perform_edit(session, reference, body, user)


class BulkEditBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ids: list[UUID] = Field(min_length=1, max_length=500)
    patch: LeadPatch

    @model_validator(mode='after')
    def bulk_fields(self):
        allowed={'rating','programId','advisorId','source','deliveryMode','leadStatus','timeZone','nextFollowupAt','demoAttendedAt','visitedDate','visitingDate'}
        if not self.patch.model_fields_set or self.patch.model_fields_set-allowed:
            raise ValueError('Provide supported bulk fields')
        return self


@router.post('/bulk')
def bulk_edit(body: BulkEditBody, user: LeadAdmin):
    from sqlalchemy.exc import SQLAlchemyError
    values=body.patch.model_dump(exclude_unset=True)
    if 'source' in values:
        labels={'web':'Website form','instagram_ad':'Instagram ad','referral':'Referral','webinar':'Webinar','paid':'Paid search'}
        values['sourceLabel']=labels.get(values['source'],values['source'])
    patch=LeadPatch.model_validate(values)
    updated,failed=0,[]
    with tenant_session(user.tenant_id) as session:
        for lead_id in body.ids:
            try:
                with session.begin_nested():
                    perform_edit(session,str(lead_id),patch,user,bulk=True)
                updated+=1
            except HTTPException as error:
                failed.append({'id':str(lead_id),'error':error.detail})
            except SQLAlchemyError:
                failed.append({'id':str(lead_id),'error':'Could not update lead'})
    return {'ok':True,'updated':updated,'failed':failed}
