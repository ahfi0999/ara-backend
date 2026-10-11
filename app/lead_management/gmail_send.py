"""Human Gmail replies with mailbox privacy and durable pre-send evidence."""
import json
import re
from uuid import UUID
from fastapi import APIRouter,HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel,Field,field_validator,model_validator
from sqlalchemy import text
from .database import tenant_session
from .identity import LeadAdmin
from .inbox_reads import parameters,MESSAGE_VISIBLE
from .media_library import ASSET_VISIBLE,lock as media_lock
from .views import user_party
from . import gmail_provider,gmail_send_provider as provider

router=APIRouter(prefix='/api/lead-management/gmail',tags=['Lead Management Gmail'])


class SendBody(BaseModel):
    to:str=Field(min_length=1,max_length=320)
    subject:str=Field(default='',max_length=1000)
    body:str=Field(default='',max_length=200000)
    bodyHtml:str|None=Field(default=None,max_length=500000)
    cc:list[str]=Field(default_factory=list,max_length=20)
    mediaAssetIds:list[UUID]=Field(default_factory=list,max_length=10)
    inReplyToMessageId:UUID|None=None

    @field_validator('to','subject')
    @classmethod
    def safe_header(cls,value):
        if re.search(r'[\r\n\x00]',value):raise ValueError('Invalid email header')
        return value.strip()

    @field_validator('cc')
    @classmethod
    def recipients(cls,values):
        result=[provider.email_address(value.strip()) for value in values]
        if not all(result):raise ValueError('Invalid CC address')
        return list(dict.fromkeys(result))

    @model_validator(mode='after')
    def content_required(self):
        if not self.body.strip() and not (self.bodyHtml or '').strip() and not self.mediaAssetIds:raise ValueError('Email content is required')
        if len(set(self.mediaAssetIds))!=len(self.mediaAssetIds):raise ValueError('Duplicate attachments')
        return self


def target_for_email(session,user,value):
    params=parameters(user,to=value.upper())
    if '@' not in value:
        row=session.execute(text('''SELECT p.id AS party_id,w.id AS work_item_id,COALESCE((SELECT value FROM contact_point cp
            WHERE cp.tenant_id=:tenant AND cp.party_id=p.id AND cp.kind='email' AND cp.valid_to IS NULL ORDER BY is_primary DESC,created_at LIMIT 1),p.email) AS email
            FROM work_item w JOIN party p ON p.id=w.party_id AND p.tenant_id=w.tenant_id WHERE w.tenant_id=:tenant AND w.number=:to AND w.type='lead'
            AND p.merged_into_party_id IS NULL LIMIT 1'''),params).mappings().first()
        if not row or not provider.email_address(row['email']):raise HTTPException(400,'No valid email address is on file for this lead')
        return dict(row,email=provider.email_address(row['email']))
    email=provider.email_address(value)
    if not email:raise HTTPException(400,'Invalid recipient email')
    session.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key,7096))'),dict(key=user.tenant_id+':'+email))
    params['email']=email
    row=session.execute(text('''SELECT p.id AS party_id,(SELECT id FROM work_item WHERE tenant_id=:tenant AND party_id=p.id AND type='lead' ORDER BY created_at DESC LIMIT 1) AS work_item_id
        FROM party p WHERE p.tenant_id=:tenant AND p.merged_into_party_id IS NULL AND (lower(p.email)=:email OR EXISTS(SELECT 1 FROM contact_point cp
        WHERE cp.tenant_id=:tenant AND cp.party_id=p.id AND cp.kind='email' AND lower(cp.value)=:email AND cp.valid_to IS NULL)) ORDER BY p.created_at LIMIT 1'''),params).mappings().first()
    if row:return dict(row,email=email)
    party=session.scalar(text("INSERT INTO party(tenant_id,kind,name,email) VALUES (:tenant,'person',:email,:email) RETURNING id"),params)
    session.execute(text("INSERT INTO contact_point(tenant_id,party_id,kind,value,label,is_primary) VALUES (:tenant,:party,'email',:email,'primary',true)"),dict(params,party=party))
    return dict(party_id=party,work_item_id=None,email=email)


def prepare(body,user):
    with tenant_session(user.tenant_id) as session:
        params=parameters(user)
        account=session.execute(text('''SELECT id,email FROM gmail_account WHERE tenant_id=:tenant AND revoked_at IS NULL AND (app_user_id=:user OR is_shared=true)
            ORDER BY (app_user_id=:user) DESC,created_at,id LIMIT 1'''),params).mappings().first()
        if not account:return None
        target=target_for_email(session,user,body.to);actor=user_party(session,user)
        subject=body.subject;parent=None;thread=None
        if body.inReplyToMessageId:
            parent_row=session.execute(text(f'''SELECT m.provider_thread_id,m.rfc822_message_id,m.subject,m.gmail_account_id,c.party_id FROM tw_message m
                JOIN tw_conversation c ON c.id=m.conversation_id AND c.tenant_id=m.tenant_id WHERE m.tenant_id=:tenant AND m.id=:id AND m.channel='email' AND {MESSAGE_VISIBLE}'''),
                dict(params,id=body.inReplyToMessageId)).mappings().first()
            if not parent_row or parent_row['party_id']!=target['party_id']:raise HTTPException(400,'Reply does not refer to an accessible email for this recipient')
            parent=parent_row['rfc822_message_id']
            # Gmail thread IDs belong to a mailbox. RFC reply headers still thread across accounts.
            if parent_row['gmail_account_id']==account['id']:thread=parent_row['provider_thread_id']
            if not subject:
                subject=parent_row['subject'] or ''
                if not subject.lower().startswith('re:'):subject='Re: '+subject
        subject=subject or '(no subject)';assets=[]
        media_lock(session,user.tenant_id)
        for asset_id in body.mediaAssetIds:
            row=session.execute(text(f'''SELECT a.* FROM media_asset a WHERE a.tenant_id=:tenant AND a.id=:id AND a.deleted_at IS NULL
                AND (a.is_library=true OR a.uploaded_by=:actor) AND {ASSET_VISIBLE} FOR UPDATE OF a'''),dict(params,id=asset_id,actor=actor)).mappings().first()
            if not row:raise HTTPException(403,'Attachment is unavailable for sending')
            assets.append(dict(row))
        if sum(int(a['size_bytes']) for a in assets)>provider.MAX_ATTACH:raise HTTPException(400,'Attachments exceed the 25 MB limit')
        conv=session.scalar(text('''INSERT INTO tw_conversation(tenant_id,party_id,channel,is_unlinked) VALUES (:tenant,:party,'email',:unlinked)
            ON CONFLICT(tenant_id,party_id,channel) DO UPDATE SET is_unlinked=EXCLUDED.is_unlinked RETURNING id'''),dict(params,party=target['party_id'],unlinked=not target['work_item_id']))
        msg=session.scalar(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,from_number,to_number,body,body_html,subject,
            to_addrs,cc_addrs,in_reply_to,gmail_account_id,sender_user_id,status,raw_payload)
            VALUES (:tenant,:conv,'outbound','email','message',:sender,:recipient,:body,:html,:subject,:tos,:cc,:parent,:account,:actor,'queued',jsonb_build_object('origin','crm_human_advisor')) RETURNING id'''),
            dict(params,conv=conv,sender=account['email'],recipient=target['email'],body=body.body,html=body.bodyHtml,subject=subject,tos=[target['email']],cc=body.cc,parent=parent,account=account['id'],actor=actor))
        for ordinal,asset in enumerate(assets):session.execute(text('INSERT INTO tw_message_media(message_id,asset_id,ordinal) VALUES (:msg,:asset,:ordinal)'),dict(msg=msg,asset=asset['id'],ordinal=ordinal))
        return dict(account=dict(account),target=target,actor=actor,subject=subject,parent=parent,thread=thread,assets=assets,conv=conv,msg=msg)


def finish(prepared,user,result,rfc822=None):
    p=prepared;status='sent' if result.ok else 'queued' if result.uncertain else 'failed'
    with tenant_session(user.tenant_id) as session:
        params=parameters(user,msg=p['msg'],conv=p['conv'],status=status,provider=result.message_id,thread=result.thread_id,rfc=rfc822,error=result.error)
        session.execute(text('''UPDATE tw_message SET status=:status,provider_message_id=:provider,provider_thread_id=:thread,rfc822_message_id=:rfc,
            error_code=:code,error_message=:error WHERE tenant_id=:tenant AND id=:msg'''),dict(params,code=None if result.ok else 'unconfirmed' if result.uncertain else 'gmail_send_failed'))
        if not result.ok and not result.uncertain:session.execute(text('DELETE FROM tw_message_media WHERE message_id=:msg'),params)
        if result.ok:
            session.execute(text('UPDATE tw_conversation SET last_message_text=:subject,last_message_at=now(),updated_at=now() WHERE tenant_id=:tenant AND id=:conv'),dict(params,subject=p['subject']))
            session.execute(text('SELECT id FROM party WHERE tenant_id=:tenant AND id=:party FOR UPDATE'),dict(params,party=p['target']['party_id']))
            session.execute(text('''INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source)
                SELECT :tenant,:party,'email',true,'outbound_email' WHERE NOT EXISTS(SELECT 1 FROM party_consent WHERE tenant_id=:tenant AND party_id=:party AND channel='email' AND valid_to IS NULL)'''),dict(params,party=p['target']['party_id']))
        if p['target']['work_item_id']:
            detail=('Sent: ' if result.ok else 'Delivery unconfirmed: ' if result.uncertain else 'Failed: ')+p['subject']
            session.execute(text('''INSERT INTO activity(tenant_id,work_item_id,party_id,actor_type,actor_party_id,actor_name,channel,verb,detail,tag,payload)
                VALUES (:tenant,:work,:party,'user',:actor,:name,'email','Email',:detail,'you',CAST(:payload AS jsonb))'''),
                dict(params,work=p['target']['work_item_id'],party=p['target']['party_id'],actor=p['actor'],name=user.name or 'You',detail=detail,
                     payload=json.dumps(dict(channel='email',kind='email',direction='outbound',mediaCount=len(p['assets'])))))


@router.post('/send')
def send(body:SendBody,user:LeadAdmin):
    prepared=prepare(body,user)
    if not prepared:return JSONResponse(status_code=503,content=dict(code='no_gmail_account',error='Connect your Gmail account in Settings, or ask an admin to connect the shared mailbox.'))
    try:
        token=gmail_provider.account_token(user.tenant_id,prepared['account']['id'],user.user_id)
        files=[];remaining=provider.MAX_ATTACH
        for asset in prepared['assets']:
            data=provider.download(asset,user.tenant_id,user.user_id,remaining);remaining-=len(data);files.append((asset,data))
        raw,rfc=provider.mime_message(prepared['account']['email'],user.name,prepared['target']['email'],body.cc,prepared['subject'],body.body,body.bodyHtml,files,prepared['parent'])
    except HTTPException as error:
        finish(prepared,user,provider.SendResult(False,error='Email could not be prepared'))
        raise error
    result=provider.send(token,raw,prepared['thread'])
    try:finish(prepared,user,result,rfc)
    except Exception:raise HTTPException(503,'Delivery record could not be updated. Check Gmail Sent before trying again.') from None
    if not result.ok:return JSONResponse(status_code=502,content=dict(error=result.error,code='delivery_unconfirmed' if result.uncertain else 'gmail_send_failed'))
    return dict(kind='sent',ok=True,messageId=str(prepared['msg']),conversationId=str(prepared['conv']),**{'from':prepared['account']['email'],'to':prepared['target']['email']})
