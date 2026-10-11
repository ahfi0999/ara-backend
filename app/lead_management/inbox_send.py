"""Human-advisor replies, preserving SMS/WhatsApp/template and web-chat flows."""
import hashlib
import hmac
import json
import re
import time
from typing import Literal
from urllib.parse import urlsplit,urlunsplit
from uuid import UUID

from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,ConfigDict,Field,model_validator
from sqlalchemy import text

from .database import tenant_session
from .identity import LeadAdmin
from .views import user_party
from .lead_edit import compose_phone
from .inbox_reads import parameters,EMAIL_SCOPE
from .media_library import ASSET_VISIBLE,lock as media_lock
from . import twilio_provider as provider

router=APIRouter(prefix='/api/lead-management/twilio',tags=['Lead Management messaging'])


class MessageBody(BaseModel):
    model_config=ConfigDict(str_strip_whitespace=True)
    body:str=Field(default='',max_length=200000)
    mediaAssetIds:list[UUID]=Field(default_factory=list,max_length=10)
    contentSid:str|None=Field(default=None,pattern=r'^HX[0-9a-fA-F]{32}$')
    contentVariables:dict[str,str]|None=None

    @model_validator(mode='after')
    def content_required(self):
        if not self.body and not self.mediaAssetIds and not self.contentSid:raise ValueError('A message, attachment or template is required')
        if self.contentSid and self.mediaAssetIds:raise ValueError('Templates cannot include runtime attachments')
        if len(set(self.mediaAssetIds))!=len(self.mediaAssetIds):raise ValueError('Duplicate attachments')
        if self.contentVariables and (len(self.contentVariables)>100 or any(len(k)>100 or len(v)>4000 for k,v in self.contentVariables.items())):raise ValueError('Template variables too large')
        return self


class SendBody(MessageBody):
    channel:Literal['sms','whatsapp']
    to:str=Field(min_length=1,max_length=200)


def target_for_phone(session,user,to):
    params=parameters(user,to=to)
    if not re.fullmatch(r'\+?\d[\d\s\-()]*',to):
        row=session.execute(text('''SELECT p.id AS party_id,w.id AS work_item_id,p.phone,p.phone_country_code FROM work_item w
            JOIN party p ON p.id=w.party_id AND p.tenant_id=w.tenant_id WHERE w.tenant_id=:tenant AND w.number=:to AND w.type='lead'
            AND p.merged_into_party_id IS NULL LIMIT 1'''),params).mappings().first()
        if not row:raise HTTPException(404,'Unknown lead')
        return dict(row,full_phone=compose_phone(row['phone_country_code'],row['phone']))
    phone=provider.e164(to)
    if not phone:raise HTTPException(400,'Invalid phone number')
    session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key,7095))'),dict(key=user.tenant_id+':'+phone))
    params.update(phone=phone,digits=phone[1:])
    row=session.execute(text(r'''SELECT p.id AS party_id,(SELECT id FROM work_item WHERE tenant_id=:tenant AND party_id=p.id AND type='lead' ORDER BY created_at DESC LIMIT 1) AS work_item_id
        FROM party p WHERE p.tenant_id=:tenant AND p.merged_into_party_id IS NULL AND (
        EXISTS(SELECT 1 FROM contact_point cp WHERE cp.tenant_id=:tenant AND cp.party_id=p.id AND cp.kind IN ('phone','whatsapp') AND cp.value=:phone AND cp.valid_to IS NULL)
        OR regexp_replace(coalesce(p.phone,''),'\D','','g')=:digits
        OR regexp_replace(coalesce(p.phone_country_code,''),'\D','','g')||regexp_replace(coalesce(p.phone,''),'\D','','g')=:digits)
        ORDER BY p.created_at LIMIT 1'''),params).mappings().first()
    if row:return dict(row,full_phone=phone)
    party=session.scalar(text("INSERT INTO party(tenant_id,kind,name,phone) VALUES (:tenant,'person',:name,:phone) RETURNING id"),dict(params,name='Unknown '+phone))
    session.execute(text("INSERT INTO contact_point(tenant_id,party_id,kind,value,label,is_primary) VALUES (:tenant,:party,'phone',:phone,'primary',true)"),dict(params,party=party))
    return dict(party_id=party,work_item_id=None,full_phone=phone)


def signed_url(cfg,asset,user):
    parsed=urlsplit(cfg.twilio_webhook_url)
    prefix=re.sub(r'/webhooks/twilio/?$','',parsed.path,flags=re.I).rstrip('/')
    base=urlunsplit((parsed.scheme,parsed.netloc,prefix,'',''));expires=int(time.time()*1000)+900000
    signature=hmac.new(cfg.twilio_auth_token.strip().encode(),f'{asset}|{user.tenant_id}|{expires}'.encode(),hashlib.sha256).hexdigest()
    return f'{base}/media/fetch/{asset}?exp={expires}&sig={signature}&tenant={user.tenant_id}'


def activity(session,user,target,channel,actor,detail,media_types):
    if not target['work_item_id']:return
    session.execute(text('''INSERT INTO activity(tenant_id,work_item_id,party_id,actor_type,actor_party_id,actor_name,channel,verb,detail,tag,payload)
        VALUES (:tenant,:work,:party,'user',:actor,:name,:channel,:verb,:detail,'you',CAST(:payload AS jsonb))'''),
        parameters(user,work=target['work_item_id'],party=target['party_id'],actor=actor,name=user.name or 'You',channel=channel,
            verb={'sms':'SMS','whatsapp':'WhatsApp','web':'Website chat'}[channel],detail=detail,
            payload=json.dumps(dict(kind='twilio_message',channel=channel,direction='outbound',mediaCount=len(media_types),mediaMimes=media_types))))


def deliver(body,user,conversation_id=None):
    with tenant_session(user.tenant_id) as session:
        if conversation_id:
            target=session.execute(text(f'''SELECT c.id,c.channel,p.id AS party_id,p.phone,p.phone_country_code,
                (SELECT id FROM work_item WHERE tenant_id=:tenant AND party_id=p.id AND type='lead' ORDER BY created_at DESC LIMIT 1) AS work_item_id
                FROM tw_conversation c JOIN party p ON p.id=c.party_id AND p.tenant_id=c.tenant_id
                WHERE c.tenant_id=:tenant AND c.id=:id AND p.merged_into_party_id IS NULL AND {EMAIL_SCOPE}'''),parameters(user,id=conversation_id)).mappings().first()
            if not target:raise HTTPException(404,'Conversation not found')
            target=dict(target);channel=target['channel'];conv=target['id']
            target['full_phone']=compose_phone(target['phone_country_code'],target['phone'])
        else:
            channel=body.channel;conv=None
            cfg=provider.configured()
            target=target_for_phone(session,user,body.to)
        actor=user_party(session,user)
        if channel=='web':
            if body.mediaAssetIds or body.contentSid:raise HTTPException(400,'Website chat supports text replies only')
            message=session.scalar(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,from_number,to_number,body,status,sender_user_id,raw_payload)
                VALUES (:tenant,:conv,'outbound','web','message','website:advisor','website:visitor',:body,'sent',:actor,
                jsonb_build_object('origin','crm_human_advisor')) RETURNING id'''),parameters(user,conv=conv,body=body.body,actor=actor))
            session.execute(text('UPDATE tw_conversation SET last_message_text=:body,last_message_at=now(),updated_at=now() WHERE tenant_id=:tenant AND id=:conv'),parameters(user,conv=conv,body=body.body))
            activity(session,user,target,channel,actor,'Sent: '+body.body,[])
            return dict(kind='ok',conversationId=str(conv),messageId=str(message),ok=True,providerMessageId=None,errorCode=None,errorMessage=None)
        if channel not in ('sms','whatsapp'):raise HTTPException(400,'Use the email composer or call action for this channel')
        if not target['full_phone']:raise HTTPException(400,'This contact has no valid phone number')
        if conversation_id:cfg=provider.configured()
        template_name=None
        if body.contentSid:
            if channel!='whatsapp':raise HTTPException(400,'Templates are WhatsApp-only')
            template=session.execute(text('SELECT friendly_name,approval_status FROM wa_template WHERE tenant_id=:tenant AND content_sid=:sid'),parameters(user,sid=body.contentSid)).mappings().first()
            if not template or template['approval_status']!='approved':raise HTTPException(400,'Select an approved WhatsApp template')
            template_name=template['friendly_name']
        media_urls=[];media_types=[];total_size=0
        if body.mediaAssetIds:media_lock(session,user.tenant_id)
        for asset in body.mediaAssetIds:
            row=session.execute(text(f'''SELECT a.id,a.content_type,a.size_bytes,a.is_library,a.uploaded_by FROM media_asset a
                WHERE a.tenant_id=:tenant AND a.id=:id AND a.deleted_at IS NULL AND {ASSET_VISIBLE} FOR UPDATE'''),parameters(user,id=asset)).mappings().first()
            if not row:raise HTTPException(400,'Unknown or unavailable media asset')
            if not row['is_library'] and row['uploaded_by']!=actor:raise HTTPException(403,'Attach your own uploads or library files')
            provider.validate_media(channel,row['content_type'],row['size_bytes'])
            total_size+=row['size_bytes'];media_types.append(row['content_type']);media_urls.append(signed_url(cfg,asset,user))
        if channel=='sms' and total_size>5*1024*1024:raise HTTPException(400,'SMS attachments together exceed 5 MB')
        if not conv:
            conv=session.scalar(text('''INSERT INTO tw_conversation(tenant_id,party_id,channel,is_unlinked) VALUES (:tenant,:party,:channel,:unlinked)
                ON CONFLICT(tenant_id,party_id,channel) DO UPDATE SET updated_at=now() RETURNING id'''),parameters(user,party=target['party_id'],channel=channel,unlinked=target['work_item_id'] is None))
        message=session.scalar(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,from_number,to_number,body,status,sender_user_id,content_sid,content_variables,raw_payload)
            VALUES (:tenant,:conv,'outbound',:channel,:sender,:recipient,:body,'queued',:actor,:sid,CAST(:variables AS jsonb),jsonb_build_object('nativeAttempt',true)) RETURNING id'''),
            parameters(user,conv=conv,channel=channel,sender=provider.e164(cfg.twilio_whatsapp_from if channel=='whatsapp' else cfg.twilio_sms_from),recipient=target['full_phone'],
                body='' if body.contentSid else body.body,actor=actor,sid=body.contentSid,variables=json.dumps(body.contentVariables) if body.contentVariables else None))
        # Pin files while the provider may be fetching them. Failed attempts
        # release these references; uncertain attempts retain their evidence.
        for ordinal,asset in enumerate(body.mediaAssetIds):session.execute(text('INSERT INTO tw_message_media(message_id,asset_id,ordinal) VALUES (:message,:asset,:ordinal)'),dict(message=message,asset=asset,ordinal=ordinal))
    result=provider.send(cfg,channel,target['full_phone'],body.body,media_urls,body.contentSid,body.contentVariables)
    try:
        with tenant_session(user.tenant_id) as session:
            params=parameters(user,id=message,conv=conv,sid=result.sid,code=result.error_code,error=result.error_message,status='sent' if result.ok else 'queued' if result.uncertain else 'failed')
            session.execute(text('UPDATE tw_message SET provider_message_id=:sid,status=:status,error_code=:code,error_message=:error WHERE tenant_id=:tenant AND id=:id'),params)
            if not result.ok and not result.uncertain:session.execute(text('DELETE FROM tw_message_media WHERE message_id=:id'),params)
            summary='[template: '+template_name+']' if template_name else body.body
            if result.ok:session.execute(text('UPDATE tw_conversation SET last_message_text=:summary,last_message_at=now(),updated_at=now() WHERE tenant_id=:tenant AND id=:conv'),dict(params,summary='[template]' if template_name else summary))
            prefix='Sent: ' if result.ok else 'Status unconfirmed: ' if result.uncertain else 'Failed: '
            activity(session,user,target,channel,actor,prefix+summary,media_types)
    except Exception:raise HTTPException(503,'Message status could not be saved. Check the conversation before retrying.') from None
    return dict(kind='ok',conversationId=str(conv),messageId=str(message),ok=result.ok,providerMessageId=result.sid,errorCode=result.error_code,errorMessage=result.error_message)


@router.post('/send')
def send(body:SendBody,user:LeadAdmin):return deliver(body,user)


@router.post('/conversations/{conversation_id}/messages')
def reply(conversation_id:UUID,body:MessageBody,user:LeadAdmin):return deliver(body,user,conversation_id)
