"""Incremental Gmail import. Scheduler-triggered background work, never mail sending."""
import json
import logging
import re
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import quote
import httpx
from fastapi import HTTPException
from sqlalchemy import text
from ..lead_connection_store import get_settings
from .database import engine,tenant_session,default_tenant
from .gmail_send import target_for_email
from . import gmail_provider,gmail_parse

logger=logging.getLogger(__name__)


class ProviderError(Exception):
    def __init__(self,status):self.status=status


def get(token,path,params=None):
    try:
        with httpx.stream('GET','https://gmail.googleapis.com/gmail/v1/users/me/'+path,params=params,
            headers={'Authorization':'Bearer '+token},timeout=10,follow_redirects=False) as response:
            if not response.is_success:raise ProviderError(response.status_code)
            data=bytearray()
            for chunk in response.iter_bytes(65536):
                data.extend(chunk)
                if len(data)>16*1024*1024:raise ValueError()
        result=json.loads(data)
        if not isinstance(result,dict):raise ValueError()
        return result
    except (httpx.HTTPError,ValueError,TypeError):raise ProviderError(502) from None


def known_contact(session,tenant,email):
    if not email:return None
    return session.execute(text('''SELECT p.id AS party_id,(SELECT id FROM work_item WHERE tenant_id=:tenant AND party_id=p.id AND type='lead' ORDER BY created_at DESC LIMIT 1) AS work_item_id
        FROM party p WHERE p.tenant_id=:tenant AND p.merged_into_party_id IS NULL AND (lower(p.email)=:email OR EXISTS(SELECT 1 FROM contact_point cp
        WHERE cp.tenant_id=:tenant AND cp.party_id=p.id AND cp.kind='email' AND lower(cp.value)=:email AND cp.valid_to IS NULL)) ORDER BY p.created_at LIMIT 1'''),dict(tenant=tenant,email=email)).mappings().first()


def ingest(tenant,account,token,message_id,cfg):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}',message_id):raise ValueError('Invalid message reference')
    params=dict(tenant=tenant,provider=message_id,account=account['id'])
    with tenant_session(tenant) as session:
        if session.scalar(text('SELECT 1 FROM tw_message WHERE tenant_id=:tenant AND provider_message_id=:provider'),params):return False
    try:raw=get(token,'messages/'+quote(message_id,safe=''),dict(format='full'))
    except ProviderError as error:
        if error.status==404:return False  # Deleted between history listing and retrieval.
        raise
    if raw.get('id')!=message_id:raise ValueError('Mismatched message reference')
    parsed=gmail_parse.parse(raw,account['email'],cfg.gmail_internal_domain)
    with tenant_session(tenant) as session:
        # Reconnection/disconnection may occur during provider I/O.
        valid=session.scalar(text('SELECT 1 FROM gmail_account WHERE tenant_id=:tenant AND id=:account AND refresh_token=:refresh AND revoked_at IS NULL FOR SHARE'),dict(params,refresh=account['refresh_token']))
        if not valid:raise HTTPException(409,'Mailbox connection changed')
        address=parsed['counterparty'];known=known_contact(session,tenant,address)
        if not address and parsed['other']:
            candidate=known_contact(session,tenant,parsed['other'])
            if candidate and candidate['work_item_id']:address=parsed['other'];known=candidate
        if gmail_parse.skip(parsed,address,known is not None,cfg.gmail_sync_mode,cfg.gmail_sync_bulk=='1'):return False
        target=dict(known) if known else target_for_email(session,SimpleNamespace(tenant_id=tenant,user_id=None),address)
        params.update(party=target['party_id'])
        if not known and parsed['direction']=='inbound' and parsed['from_name']:
            session.execute(text('UPDATE party SET name=:name WHERE tenant_id=:tenant AND id=:party AND name=:email'),dict(params,name=parsed['from_name'][:1000],email=address))
        session.execute(text('SELECT id FROM party WHERE tenant_id=:tenant AND id=:party FOR UPDATE'),params)
        conv=session.scalar(text('''INSERT INTO tw_conversation(tenant_id,party_id,channel,is_unlinked) VALUES (:tenant,:party,'email',:unlinked)
            ON CONFLICT(tenant_id,party_id,channel) DO UPDATE SET is_unlinked=EXCLUDED.is_unlinked RETURNING id'''),dict(params,unlinked=not target['work_item_id']))
        msg=session.scalar(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,from_number,to_number,body,body_html,subject,to_addrs,cc_addrs,
            provider_message_id,provider_thread_id,rfc822_message_id,in_reply_to,gmail_account_id,status,sent_at,raw_payload)
            VALUES (:tenant,:conv,:direction,'email','message',:sender,:recipient,:body,:html,:subject,:tos,:cc,:provider,:thread,:rfc,:parent,:account,:status,:sent,CAST(:raw AS jsonb))
            ON CONFLICT(provider_message_id) WHERE provider_message_id IS NOT NULL DO NOTHING RETURNING id'''),
            dict(params,conv=conv,direction=parsed['direction'],sender=parsed['from_addr'],recipient=parsed['to'][0] if parsed['to'] else account['email'],body=parsed['body'],html=parsed['html'],subject=parsed['subject'],tos=parsed['to'],cc=parsed['cc'],
                 thread=parsed['thread'],rfc=parsed['rfc'],parent=parsed['parent'],status='received' if parsed['direction']=='inbound' else 'sent',sent=parsed['sent'],raw=json.dumps(dict(labelIds=parsed['labels'],origin='native_gmail_sync'))))
        if not msg:return False
        # A private connected mailbox must never create a shared lead record.
        if parsed['direction']=='inbound' and account.get('is_shared'):
            from ..lead_capture import ensure_lead
            captured=ensure_lead(session,tenant,target['party_id'],'Email')
            target['work_item_id']=captured['id']
            session.execute(text('UPDATE tw_conversation SET is_unlinked=false WHERE tenant_id=:tenant AND id=:conv'),dict(params,conv=conv))
        for ordinal,attachment in enumerate(parsed['attachments']):
            asset=session.scalar(text('''INSERT INTO media_asset(tenant_id,filename,content_type,size_bytes,blob_url,is_library,source,provider_hosted)
                VALUES (:tenant,:filename,:content_type,:size_bytes,:url,false,'gmail_attachment',true) RETURNING id'''),
                dict(params,**attachment,url=f"gmail://{account['id']}/{message_id}/{attachment['attachmentId']}"))
            session.execute(text('INSERT INTO tw_message_media(message_id,asset_id,ordinal) VALUES (:msg,:asset,:ordinal)'),dict(msg=msg,asset=asset,ordinal=ordinal))
        inbound=parsed['direction']=='inbound'
        session.execute(text('''UPDATE tw_conversation SET last_message_text=CASE WHEN last_message_at IS NULL OR last_message_at<=:sent THEN :subject ELSE last_message_text END,
            last_message_at=GREATEST(last_message_at,:sent),last_inbound_at=CASE WHEN :inbound THEN GREATEST(last_inbound_at,:sent) ELSE last_inbound_at END,
            unread_count=unread_count+CASE WHEN :inbound THEN 1 ELSE 0 END,updated_at=now() WHERE tenant_id=:tenant AND id=:conv'''),dict(params,conv=conv,sent=parsed['sent'],subject=parsed['subject'],inbound=inbound))
        if inbound:
            session.execute(text('''INSERT INTO party_consent(tenant_id,party_id,channel,opt_in,source) SELECT :tenant,:party,'email',true,'inbound_email'
                WHERE NOT EXISTS(SELECT 1 FROM party_consent WHERE tenant_id=:tenant AND party_id=:party AND channel='email' AND valid_to IS NULL)'''),params)
        if target['work_item_id']:
            actor=session.scalar(text('SELECT id FROM party WHERE tenant_id=:tenant AND is_system=true LIMIT 1'),params)
            if not actor:raise HTTPException(503,'System actor is not configured')
            # Shared lead timelines must not reveal private-mailbox message text.
            session.execute(text('''INSERT INTO activity(tenant_id,work_item_id,party_id,actor_type,actor_party_id,actor_name,channel,verb,detail,tag,payload)
                VALUES (:tenant,:work,:party,'system',:actor,'Mailbox','email','Email',:detail,'auto',CAST(:payload AS jsonb))'''),
                dict(params,actor=actor,work=target['work_item_id'],detail='Email received' if inbound else 'Email sent',payload=json.dumps(dict(channel='email',gmailAccountId=str(account['id']),messageId=str(msg)))))
        return True


def watermark(tenant,account,cursor):
    if not re.fullmatch(r'\d+',str(cursor)):raise ValueError('Invalid Gmail cursor')
    with tenant_session(tenant) as session:
        changed=session.scalar(text('''UPDATE gmail_account SET history_id=:cursor,last_synced_at=now(),sync_error_count=0,sync_error=NULL,updated_at=now()
            WHERE tenant_id=:tenant AND id=:id AND refresh_token=:refresh AND revoked_at IS NULL RETURNING id'''),
            dict(tenant=tenant,id=account['id'],refresh=account['refresh_token'],cursor=str(cursor)))
        if not changed:raise HTTPException(409,'Mailbox connection changed')


def sync_account(tenant,account,cfg):
    token=gmail_provider.account_token(tenant,account['id']);cursor=account['history_id'];inserted=0
    if cursor:
        page_token=None;latest=cursor
        try:
            for _ in range(100):
                page=get(token,'history',dict(startHistoryId=cursor,historyTypes='messageAdded',maxResults=100,**(dict(pageToken=page_token) if page_token else {})))
                ids=dict.fromkeys(item['message']['id'] for h in page.get('history',[]) for item in h.get('messagesAdded',[]))
                for message_id in ids:inserted+=int(ingest(tenant,account,token,message_id,cfg))
                latest=page.get('historyId',latest);page_token=page.get('nextPageToken')
                if not page_token:watermark(tenant,account,latest);return inserted
            raise ValueError('Mailbox history exceeds one sync run')
        except ProviderError as error:
            if error.status!=404:raise
    # Capture the watermark BEFORE backfill so mail arriving during import is replayed on the next tick.
    profile=get(token,'profile');page_token=None;seen=0
    for _ in range(2):
        page=get(token,'messages',dict(q='newer_than:30d',maxResults=50,**(dict(pageToken=page_token) if page_token else {})))
        for message in page.get('messages',[]):
            if seen>=100:break
            inserted+=int(ingest(tenant,account,token,message['id'],cfg));seen+=1
        page_token=page.get('nextPageToken')
        if not page_token or seen>=100:break
    watermark(tenant,account,profile['historyId']);return inserted


@contextmanager
def job_lock(tenant):
    with engine().connect().execution_options(isolation_level='AUTOCOMMIT') as connection:
        params=dict(key=tenant+':gmail-sync')
        locked=connection.scalar(text('SELECT pg_try_advisory_lock(hashtextextended(:key,7098))'),params)
        try:yield locked
        finally:
            if locked:connection.execute(text('SELECT pg_advisory_unlock(hashtextextended(:key,7098))'),params)


def sync():
    cfg=get_settings()
    if not cfg.google_client_id or not cfg.google_client_secret:return
    tenant=default_tenant()
    with job_lock(tenant) as locked:
        if not locked:return
        with tenant_session(tenant) as session:
            accounts=[dict(row) for row in session.execute(text('''SELECT id,email,refresh_token,history_id,is_shared FROM gmail_account
                WHERE tenant_id=:tenant AND revoked_at IS NULL AND sync_error_count<10 ORDER BY last_synced_at NULLS FIRST,id'''),dict(tenant=tenant)).mappings()]
        for account in accounts:
            try:sync_account(tenant,account,cfg)
            except Exception as error:
                dead=(isinstance(error,ProviderError) and error.status==401) or isinstance(error,gmail_provider.MailboxRevoked)
                with tenant_session(tenant) as session:
                    session.execute(text('''UPDATE gmail_account SET sync_error_count=sync_error_count+1,sync_error='Mailbox synchronization failed; reconnect if needed',
                        revoked_at=CASE WHEN :dead THEN now() ELSE revoked_at END,updated_at=now() WHERE tenant_id=:tenant AND id=:id AND refresh_token=:refresh AND revoked_at IS NULL'''),
                        dict(tenant=tenant,id=account['id'],refresh=account['refresh_token'],dead=dead))
                logger.warning('A Gmail account synchronization failed; its existing cursor was retained.')
