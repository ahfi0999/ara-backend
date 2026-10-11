"""Atomic lead creation with canonical contacts and truthful creation history."""
import json
from datetime import date
from typing import Literal
from uuid import UUID
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,ConfigDict,Field,field_validator,model_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .lead_edit import LeadPatch,STAGES,compose_phone,sync_contact
from .notes import activity
from .notifications import emit_event

router=APIRouter(prefix='/api/lead-management/leads',tags=['Lead Management creation'])


class LeadCreate(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True,coerce_numbers_to_str=True)
    name:str=Field(min_length=1,max_length=1000)
    email:str|None=Field(default=None,max_length=1000)
    phone:str|None=Field(default=None,max_length=100)
    phoneCountryCode:str|None=None
    city:str|None=Field(default=None,max_length=1000)
    program:str|None=Field(default=None,max_length=1000)
    programId:UUID|None=None
    value:str|None=Field(default=None,max_length=100)
    source:str=Field(default='web',max_length=1000)
    sourceLabel:str=Field(default='Website form',max_length=1000)
    stage:Literal['new','qual','demo','neg','won']='new'
    score:int=Field(default=50,ge=0,le=100)
    heat:Literal['hot','warm','cold']|None=None
    rating:Literal['new lead','attempted','cold','lukewarm','warm','hot','superhot','enrolled']='new lead'
    nbaLabel:str=Field(default='Reach out today',max_length=4000)
    nbaIcon:str=Field(default='send',max_length=1000)
    advisorId:UUID|None=None
    description:str|None=Field(default=None,max_length=200000)
    leadStatus:str|None=None
    nextFollowupAt:date|None=None
    visitingDate:date|None=None
    deliveryMode:Literal['online','classroom','hybrid']|None=None

    @model_validator(mode='before')
    @classmethod
    def normalize(cls,data):
        return LeadPatch.normalize(data)

    @field_validator('value')
    @classmethod
    def price(cls,value):return LeadPatch.quoted_price(value)

    @field_validator('phoneCountryCode')
    @classmethod
    def country_code(cls,value):return LeadPatch.country_code(value)

    @field_validator('leadStatus')
    @classmethod
    def status(cls,value):return LeadPatch.status(value)


def initials(name):
    parts=name.split()
    return (parts[0][0]+parts[1][0] if len(parts)>1 else name[:2]).upper()


def avatar(name):
    value=0
    # Match JS charCodeAt(0) for each Unicode code point.
    for char in name:
        first=int.from_bytes(char.encode('utf-16-le')[:2],'little')
        value=(value*31+first)&0xffffffff
    return ['magenta','violet','blue','ochre','ok','mute','vm'][value%7]


@router.post('',status_code=201)
def create(body:LeadCreate,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params={'tenant':user.tenant_id}
        if body.advisorId:
            advisor=session.execute(text('SELECT party_id,name FROM app_user WHERE tenant_id=:tenant AND id=:advisor AND active=true'),dict(**params,advisor=body.advisorId)).mappings().first()
            if not advisor:raise HTTPException(404,'Advisor not found or inactive')
        else:
            advisor=session.execute(text("SELECT party_id,name FROM app_user WHERE tenant_id=:tenant AND role='admin' AND active=true ORDER BY created_at LIMIT 1"),params).mappings().first()
        program_id,program_name=body.programId,body.program
        if program_id or program_name:
            condition='id=:program' if program_id else 'LOWER(name)=LOWER(:program)'
            program=session.execute(text(f'SELECT id,name,enabled FROM program WHERE tenant_id=:tenant AND {condition} LIMIT 1'),dict(**params,program=program_id or program_name)).mappings().first()
            if program_id and not program:raise HTTPException(404,'Program not found')
            if program:
                if not program['enabled']:raise HTTPException(409,'Program is inactive')
                program_id,program_name=program['id'],program['name']
        party=session.scalar(text("""INSERT INTO party(tenant_id,kind,name,email,phone,phone_country_code,city,identifiers,attributes)
            VALUES (:tenant,'person',:name,:email,:phone,:phoneCountryCode,:city,CAST(:identifiers AS jsonb),CAST(:attributes AS jsonb)) RETURNING id"""),
            dict(**params,**body.model_dump(),identifiers=json.dumps({'source':body.source}),attributes=json.dumps({'initials':initials(body.name)})))
        contacts=dict(**params,party=party)
        sync_contact(session,contacts,'email',body.email)
        sync_contact(session,contacts,'phone',compose_phone(body.phoneCountryCode,body.phone))
        session.execute(text("INSERT INTO party_role(tenant_id,party_id,role) VALUES (:tenant,:party,'lead')"),contacts)
        number='LEAD-'+str(session.scalar(text("SELECT nextval('seq_lead')")))
        assigned=advisor['party_id'] if advisor else None
        work=session.scalar(text("""INSERT INTO work_item(tenant_id,number,type,party_id,assignee_id,state)
            VALUES (:tenant,:number,'lead',:party,:advisor,:state) RETURNING id"""),
            dict(**contacts,number=number,advisor=assigned,state='closed_won' if body.stage=='won' else 'in_progress' if body.stage=='neg' else 'open'))
        heat=body.heat or ('hot' if body.score>=75 else 'warm' if body.score>=45 else 'cold')
        session.execute(text('''INSERT INTO lead(work_item_id,tenant_id,source,source_label,score,score_label,score_desc,heat,rating,
            lead_status,program,program_id,value,description,stage,stage_label,advisor_id,avatar,initials,nba_icon,nba_label,nba_ghost,
            nba_headline,nba_why,next_followup_at,visiting_date,delivery_mode)
            VALUES (:work,:tenant,:source,:sourceLabel,:score,:score_label,:score_desc,:heat,:rating,:leadStatus,:program_name,:program_id,
            :value,:description,:stage,:stage_label,:advisor,:avatar,:initials,:nbaIcon,:nbaLabel,false,:headline,:why,:nextFollowupAt,:visitingDate,:deliveryMode)'''),
            dict(body.model_dump(),**params,work=work,heat=heat,score_label=heat.capitalize()+' lead',
                score_desc='Initial score entered when this lead was created.',program_name=program_name,program_id=program_id,
                stage_label=STAGES[body.stage],advisor=assigned,avatar=avatar(body.name),initials=initials(body.name),
                headline=body.nbaLabel,why='Suggested next step recorded at lead creation.'))
        # Preserve the existing bootstrap policy and its explicit automatic source.
        # Creating a party does not send any campaign or claim customer-provided consent.
        for channel in ('whatsapp','sms','email'):
            session.execute(text("""INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source)
                SELECT :tenant,:party,:channel,true,'auto_on_lead_create'
                WHERE NOT EXISTS(SELECT 1 FROM party_consent WHERE tenant_id=:tenant AND party_id=:party AND channel=:channel AND valid_to IS NULL)"""),dict(**contacts,channel=channel))
        # The old route fabricated sent messages, payments and engagement signals.
        # Record only this real operation; agent jobs add their own verified results.
        activity(session,user,{'id':work,'party_id':party},'Lead created',
            f'{body.name} · {STAGES[body.stage]} · Initial score: {body.score}',
            {'when':'Just now','kind':'create','score':body.score,'stage':body.stage,'source':body.source})
    emit_event(user.tenant_id,'lead.created',dict(leadId=str(work),number=number,name=body.name,email=body.email,phone=body.phone,
        city=body.city,program=program_name,source=body.source,sourceLabel=body.sourceLabel,advisorName=advisor['name'] if advisor else None,
        stage=body.stage,score=body.score,heat=heat,rating=body.rating))
    return {'lead':{'id':work,'number':number}}
