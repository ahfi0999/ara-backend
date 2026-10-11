"""Promote an inbox party once, preserving its conversations and contact identity."""
import json
from uuid import UUID
from fastapi import APIRouter,HTTPException
from pydantic import Field
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .inbox_reads import EMAIL_SCOPE,context,parameters
from .lead_create import LeadCreate,initials
from .lead_edit import sync_contact,compose_phone

router=APIRouter(prefix='/api/lead-management/twilio/conversations',tags=['Lead Management inbox'])


class PromoteBody(LeadCreate):
    name:str|None=Field(default=None,min_length=1,max_length=1000)
    source:str='inbound_message'
    sourceLabel:str='Inbound message'
    description:str|None='Promoted from inbox'


@router.post('/{conversation_id}/promote-to-lead')
def promote(conversation_id:UUID,user:LeadAdmin,body:PromoteBody|None=None):
    body=body or PromoteBody()
    with tenant_session(user.tenant_id) as session:
        params=parameters(user,id=conversation_id)
        party=session.execute(text(f'''SELECT p.* FROM party p JOIN tw_conversation c ON c.party_id=p.id AND c.tenant_id=p.tenant_id
            WHERE p.tenant_id=:tenant AND c.id=:id AND {EMAIL_SCOPE} FOR UPDATE OF p'''),params).mappings().first()
        if not party:raise HTTPException(404,'Conversation not found')
        if party['is_merged']:raise HTTPException(409,'This party has been merged; open the surviving record')
        conv=context(session,user,conversation_id)
        existing=session.scalar(text("SELECT number FROM work_item WHERE tenant_id=:tenant AND party_id=:party AND type='lead' ORDER BY created_at DESC LIMIT 1"),dict(tenant=user.tenant_id,party=party['id']))
        if existing:
            session.execute(text('UPDATE tw_conversation SET is_unlinked=false,updated_at=now() WHERE tenant_id=:tenant AND id=:id'),params)
            return dict(kind='ok',number=existing,alreadyLead=True)
        advisor=None
        if body.advisorId:
            advisor=session.scalar(text('SELECT party_id FROM app_user WHERE tenant_id=:tenant AND id=:id AND active=true'),dict(tenant=user.tenant_id,id=body.advisorId))
            if not advisor:raise HTTPException(404,'Advisor not found or inactive')
        program_id,program_name=body.programId,body.program
        if program_id or program_name:
            condition='id=:program' if program_id else 'lower(name)=lower(:program)'
            program=session.execute(text(f'SELECT id,name,enabled FROM program WHERE tenant_id=:tenant AND {condition} LIMIT 1'),dict(tenant=user.tenant_id,program=program_id or program_name)).mappings().first()
            if program_id and not program:raise HTTPException(404,'Program not found')
            if program:
                if not program['enabled']:raise HTTPException(409,'Program is inactive')
                program_id,program_name=program['id'],program['name']
        contact=dict(tenant=user.tenant_id,party=party['id']);changes={}
        final_name=party['name']
        if body.name and (party['name'] or '').startswith('Unknown'):changes['name']=body.name;final_name=body.name
        for key,column in [('email','email'),('city','city'),('phoneCountryCode','phone_country_code'),('phone','phone')]:
            if getattr(body,key):changes[column]=getattr(body,key)
        if changes:
            session.execute(text('UPDATE party SET '+','.join(f'{column}=:{column}' for column in changes)+',updated_at=now() WHERE tenant_id=:tenant AND id=:party'),dict(contact,**changes))
        if body.email:sync_contact(session,contact,'email',body.email)
        if body.phone or body.phoneCountryCode:sync_contact(session,contact,'phone',compose_phone(body.phoneCountryCode or party['phone_country_code'],body.phone or party['phone']))
        number='LEAD-'+str(session.scalar(text("SELECT nextval('seq_lead')")))
        work=session.scalar(text('''INSERT INTO work_item(tenant_id,number,type,party_id,assignee_id,state,priority,attributes)
            VALUES (:tenant,:number,'lead',:party,:advisor,'open',3,CAST(:attributes AS jsonb)) RETURNING id'''),dict(contact,number=number,advisor=advisor,attributes=json.dumps(dict(source=body.source or 'inbound_message',sourceLabel=body.sourceLabel or 'Inbound message'))))
        session.execute(text('''INSERT INTO lead(work_item_id,tenant_id,source,source_label,score,rating,stage,stage_label,heat,advisor_id,avatar,initials,
            description,program,program_id,value,lead_status,nba_label,nba_icon,next_followup_at,visiting_date,delivery_mode)
            VALUES (:work,:tenant,:source,:sourceLabel,50,:rating,'new','New inbound','warm',:advisor,'blue',:initials,
            :description,:program_name,:program_id,:value,:leadStatus,:nbaLabel,'send',:nextFollowupAt,:visitingDate,:deliveryMode)'''),
            dict(body.model_dump(),tenant=user.tenant_id,work=work,advisor=advisor,initials=initials(final_name),program_name=program_name,program_id=program_id))
        session.execute(text("INSERT INTO party_role(tenant_id,party_id,role,valid_from) VALUES (:tenant,:party,'lead',CURRENT_DATE) ON CONFLICT(party_id,role,valid_from) DO NOTHING"),contact)
        for channel in ('whatsapp','sms'):
            session.execute(text('''INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source)
                SELECT :tenant,:party,:channel,true,'inbound_reply'
                WHERE NOT EXISTS(SELECT 1 FROM party_consent WHERE tenant_id=:tenant AND party_id=:party AND channel=:channel AND valid_to IS NULL)'''),dict(contact,channel=channel))
        session.execute(text('UPDATE tw_conversation SET is_unlinked=false,updated_at=now() WHERE tenant_id=:tenant AND id=:id'),params)
        return dict(kind='ok',number=number,alreadyLead=False)
