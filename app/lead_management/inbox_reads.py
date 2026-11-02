"""Inbox reads with tenant and private-mailbox visibility applied consistently."""
import hashlib
import hmac
import re
import time
from datetime import datetime
from typing import Annotated
from urllib.parse import urlsplit,urlunsplit
from uuid import UUID
from fastapi import APIRouter,HTTPException,Query
from sqlalchemy import text
from ..lead_connection_store import get_settings
from .database import tenant_session
from .identity import LeadAdmin

router=APIRouter(prefix='/api/lead-management/twilio',tags=['Lead Management inbox'])
MESSAGE_VISIBLE='''(m.channel<>'email' OR EXISTS(SELECT 1 FROM gmail_account ga WHERE ga.tenant_id=:tenant AND ga.id=m.gmail_account_id
    AND ga.revoked_at IS NULL AND (ga.app_user_id=:user OR ga.is_shared=true))
    OR (m.kind IN ('note','call_log') AND m.sender_user_id=(SELECT party_id FROM app_user WHERE tenant_id=:tenant AND id=:user)))'''
EMAIL_SCOPE='''(c.channel<>'email' OR EXISTS(SELECT 1 FROM tw_message m JOIN gmail_account ga ON ga.id=m.gmail_account_id AND ga.tenant_id=m.tenant_id
    WHERE m.tenant_id=:tenant AND m.conversation_id=c.id AND m.channel='email' AND ga.revoked_at IS NULL AND (ga.app_user_id=:user OR ga.is_shared=true)))'''
LEAD='''LEFT JOIN LATERAL(SELECT w.id,w.number,l.rating,au.id AS advisor_id,au.name AS advisor_name FROM work_item w
    LEFT JOIN lead l ON l.work_item_id=w.id AND l.tenant_id=w.tenant_id LEFT JOIN app_user au ON au.party_id=l.advisor_id AND au.tenant_id=w.tenant_id
    WHERE w.tenant_id=:tenant AND w.party_id=p.id AND w.type='lead' ORDER BY w.created_at DESC LIMIT 1) wi ON TRUE'''
# A shared party can have messages from several Gmail accounts. Never expose a
# private mailbox's last-message preview merely because one other message is shared.
VISIBLE=f'''WITH visible_conversations AS (
    SELECT c.id,c.tenant_id,c.party_id,c.channel,c.status,c.assigned_user_id,c.unread_count,c.is_unlinked,c.created_at,c.updated_at,
      CASE WHEN c.channel='email' THEN last_visible.body ELSE c.last_message_text END AS last_message_text,
      CASE WHEN c.channel='email' THEN last_visible.sent_at ELSE c.last_message_at END AS last_message_at,
      CASE WHEN c.channel='email' THEN (SELECT max(m.sent_at) FROM tw_message m WHERE m.tenant_id=:tenant AND m.conversation_id=c.id AND m.direction='inbound' AND m.kind='message' AND {MESSAGE_VISIBLE}) ELSE c.last_inbound_at END AS last_inbound_at
    FROM tw_conversation c LEFT JOIN LATERAL(SELECT m.body,m.sent_at FROM tw_message m WHERE m.tenant_id=:tenant AND m.conversation_id=c.id AND m.kind='message' AND {MESSAGE_VISIBLE} ORDER BY m.sent_at DESC LIMIT 1) last_visible ON c.channel='email'
    WHERE c.tenant_id=:tenant AND {EMAIL_SCOPE})'''
COLUMNS='''c.id,c.channel,c.status,c.assigned_user_id AS "assignedUserId",c.last_message_text AS "lastMessageText",
    c.last_message_at AS "lastMessageAt",c.last_inbound_at AS "lastInboundAt",c.unread_count AS "unreadCount",c.is_unlinked AS "isUnlinked",c.updated_at AS "updatedAt",
    p.id AS "partyId",p.name AS "partyName",p.phone AS "partyPhone",p.email AS "partyEmail",
    wi.number AS "leadNumber",wi.rating AS "leadRating",wi.advisor_id AS "advisorId",wi.advisor_name AS "advisorName"'''
FILTER='''(:assignee='' OR (:assignee='unassigned' AND c.assigned_user_id IS NULL) OR
    (:assignee='me' AND c.assigned_user_id=(SELECT party_id FROM app_user WHERE tenant_id=:tenant AND id=:user)) OR c.assigned_user_id::text=:assignee)
    AND (:rating='' OR wi.rating=:rating) AND (:unread=false OR c.unread_count>0)
    AND (:q='' OR p.name ILIKE :search OR p.phone ILIKE :search OR p.email ILIKE :search OR c.last_message_text ILIKE :search)'''


def parameters(user,**values):return dict(tenant=user.tenant_id,user=user.user_id,**values)


def media_url(asset_id,tenant=None):
    cfg=get_settings()
    if any(not getattr(cfg,'twilio_'+key).strip() for key in ('account_sid','auth_token','sms_from','whatsapp_from','webhook_url')):return None
    url=urlsplit(cfg.twilio_webhook_url)
    if url.scheme not in ('https','http') or not url.netloc:return None
    prefix=re.sub(r'/webhooks/twilio/?$','',url.path,flags=re.I).rstrip('/')
    base=urlunsplit((url.scheme,url.netloc,prefix,'',''));expires=int(time.time()*1000)+900000
    payload=f'{asset_id}|{tenant}|{expires}' if tenant else f'{asset_id}|{expires}'
    sig=hmac.new(cfg.twilio_auth_token.strip().encode(),payload.encode(),hashlib.sha256).hexdigest()
    return f'{base}/media/fetch/{asset_id}?exp={expires}&sig={sig}'+(f'&tenant={tenant}' if tenant else '')


@router.get('/inbound-events')
def inbound_events(user:LeadAdmin,since:str|None=None):
    try:timestamp=datetime.fromisoformat((since or '').replace('Z','+00:00'))
    except ValueError:return dict(events=[])
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text(f'''SELECT m.id,m.conversation_id AS "conversationId",m.channel,m.body,m.sent_at AS "sentAt",
            p.name AS "partyName",p.phone AS "partyPhone",wi.number AS "leadNumber",wi.rating AS "leadRating"
            FROM tw_message m JOIN tw_conversation c ON c.id=m.conversation_id AND c.tenant_id=m.tenant_id
            JOIN party p ON p.id=c.party_id AND p.tenant_id=c.tenant_id {LEAD}
            WHERE m.tenant_id=:tenant AND m.direction='inbound' AND m.kind='message' AND m.sent_at>:since AND {MESSAGE_VISIBLE}
            ORDER BY m.sent_at ASC LIMIT 20'''),parameters(user,since=timestamp)).mappings().all()
        return dict(events=[dict(row) for row in rows])


@router.get('/conversations')
def listing(user:LeadAdmin,q:Annotated[str,Query(max_length=2000)]='',channel:str='',assignee:str='',rating:str='',unread:str='',sort:str='newest',limit:Annotated[int,Query(ge=1,le=500)]=200):
    order={'oldest':'c.last_message_at ASC NULLS LAST,c.updated_at ASC','unread':'c.unread_count DESC,c.last_message_at DESC NULLS LAST'}.get(sort.lower(),'c.last_message_at DESC NULLS LAST,c.updated_at DESC')
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text(f'''{VISIBLE} SELECT {COLUMNS} FROM visible_conversations c JOIN party p ON p.id=c.party_id AND p.tenant_id=c.tenant_id {LEAD}
            WHERE (:channel='' OR c.channel=:channel) AND {FILTER} ORDER BY {order} LIMIT :limit'''),parameters(user,q=q.strip(),search='%'+q.strip()+'%',channel=channel.strip().lower(),assignee=assignee.strip(),rating=rating.strip().lower(),unread=unread=='1',limit=limit)).mappings().all()
        return dict(conversations=[dict(row) for row in rows])


@router.get('/conversations/counts')
def counts(user:LeadAdmin,q:Annotated[str,Query(max_length=2000)]='',assignee:str='',rating:str='',unread:str=''):
    with tenant_session(user.tenant_id) as session:
        rows=session.execute(text(f'''{VISIBLE} SELECT c.channel,count(*)::int AS total,count(*) FILTER(WHERE c.unread_count>0)::int AS unread
            FROM visible_conversations c JOIN party p ON p.id=c.party_id AND p.tenant_id=c.tenant_id {LEAD}
            WHERE {FILTER} GROUP BY c.channel'''),parameters(user,q=q.strip(),search='%'+q.strip()+'%',assignee=assignee.strip(),rating=rating.strip().lower(),unread=unread=='1')).mappings().all()
        return dict(all=sum(row['total'] for row in rows),allUnread=sum(row['unread'] for row in rows),byChannel={row['channel']:dict(total=row['total'],unread=row['unread']) for row in rows})


@router.get('/conversations/{conversation_id}')
def detail(conversation_id:UUID,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        params=parameters(user,id=conversation_id)
        row=session.execute(text(f'''{VISIBLE} SELECT {COLUMNS},c.created_at AS "createdAt",p.city AS "partyCity"
            FROM visible_conversations c JOIN party p ON p.id=c.party_id AND p.tenant_id=c.tenant_id {LEAD} WHERE c.id=:id'''),params).mappings().first()
        if not row:raise HTTPException(404,'Conversation not found')
        messages=session.execute(text(f'''SELECT m.id,m.direction,m.channel,m.kind,m.meta,m.from_number AS "fromNumber",m.to_number AS "toNumber",m.body,
            m.content_sid AS "contentSid",m.content_variables AS "contentVariables",m.campaign_id AS "campaignId",wt.friendly_name AS "templateName",wt.types AS "templateTypes",
            m.provider_message_id AS "providerMessageId",m.status,m.error_code AS "errorCode",m.error_message AS "errorMessage",m.sender_user_id AS "senderUserId",
            m.sent_at AS "sentAt",m.delivered_at AS "deliveredAt",m.subject,m.body_html AS "bodyHtml",m.to_addrs AS "toAddrs",m.cc_addrs AS "ccAddrs",m.provider_thread_id AS "providerThreadId",
            COALESCE((SELECT jsonb_agg(jsonb_build_object('assetId',a.id,'filename',a.filename,'contentType',a.content_type,'sizeBytes',a.size_bytes,'providerHosted',a.provider_hosted,'ordinal',mm.ordinal) ORDER BY mm.ordinal)
                FROM tw_message_media mm JOIN media_asset a ON a.id=mm.asset_id AND a.tenant_id=:tenant WHERE mm.message_id=m.id),'[]'::jsonb) AS media
            FROM tw_message m LEFT JOIN wa_template wt ON wt.tenant_id=m.tenant_id AND wt.content_sid=m.content_sid
            WHERE m.tenant_id=:tenant AND m.conversation_id=:id AND {MESSAGE_VISIBLE} ORDER BY m.sent_at ASC LIMIT 500'''),params).mappings().all()
        result=[]
        for message in messages:
            item=dict(message)
            for asset in item['media']:
                url=media_url(asset['assetId'],user.tenant_id)
                if url:asset['fetchUrl']=url
            result.append(item)
        return dict(conversation=dict(row),messages=result)


def context(session,user,conversation_id):
    row=session.execute(text(f'''SELECT c.id,c.party_id,c.channel,
        (SELECT id FROM work_item WHERE tenant_id=:tenant AND party_id=c.party_id AND type='lead' ORDER BY created_at DESC LIMIT 1) AS work_item_id
        FROM tw_conversation c WHERE c.tenant_id=:tenant AND c.id=:id AND {EMAIL_SCOPE} FOR UPDATE OF c'''),parameters(user,id=conversation_id)).mappings().first()
    if not row:raise HTTPException(404,'Conversation not found')
    return row
