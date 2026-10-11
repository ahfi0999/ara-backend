"""Bounded campaign dispatch with committed claims and no ambiguous-send retries."""
import json
import re
from time import monotonic
from sqlalchemy import text
from .database import tenant_session,default_tenant
from .lead_edit import compose_phone
from . import twilio_provider as provider


def bindings(values,context):
    result={}
    for key,value in (values or {}).items():
        value=str(value or '');match=re.fullmatch(r'\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}',value.strip())
        if match:
            value=context
            for part in match[1].split('.'):value=value.get(part) if isinstance(value,dict) else None
            value='' if value is None else str(value)
        result[key]=value
    return result


def claim(tenant,campaign_id,cfg):
    params=dict(tenant=tenant,campaign=campaign_id)
    with tenant_session(tenant) as session:
        campaign=session.execute(text("SELECT * FROM campaign WHERE tenant_id=:tenant AND id=:campaign AND status='running' FOR UPDATE SKIP LOCKED"),params).mappings().first()
        if not campaign:return None
        template=session.scalar(text("SELECT 1 FROM wa_template WHERE tenant_id=:tenant AND content_sid=:sid AND approval_status='approved'"),dict(params,sid=campaign['content_sid']))
        if not template:
            session.execute(text("UPDATE campaign SET status='paused' WHERE tenant_id=:tenant AND id=:campaign"),params)
            return None
        # Count reservations as well as completed sends so concurrent runs cannot exceed the cap.
        today=session.scalar(text("SELECT count(*) FROM campaign_recipient WHERE tenant_id=:tenant AND campaign_id=:campaign AND (sent_at::date=CURRENT_DATE OR (status='sending' AND sending_at::date=CURRENT_DATE))"),params)
        if campaign['daily_cap'] is not None and today>=campaign['daily_cap']:
            session.execute(text("UPDATE campaign SET status='paused' WHERE tenant_id=:tenant AND id=:campaign"),params)
            return None
        recent=session.scalar(text("SELECT count(*) FROM campaign_recipient WHERE tenant_id=:tenant AND campaign_id=:campaign AND sending_at>now()-interval '60 seconds'"),params)
        if recent>=min(100,max(1,campaign['send_rate_per_sec']*60)):return None
        rec=session.execute(text('''SELECT cr.id,cr.party_id,cr.work_item_id,p.name,p.phone,p.phone_country_code,p.email,p.city,p.merged_into_party_id,
            w.number,l.program,l.stage FROM campaign_recipient cr JOIN party p ON p.id=cr.party_id AND p.tenant_id=cr.tenant_id
            LEFT JOIN work_item w ON w.id=cr.work_item_id AND w.tenant_id=cr.tenant_id LEFT JOIN lead l ON l.work_item_id=w.id AND l.tenant_id=w.tenant_id
            WHERE cr.tenant_id=:tenant AND cr.campaign_id=:campaign AND cr.status='pending' ORDER BY cr.queued_at,cr.id FOR UPDATE OF cr SKIP LOCKED LIMIT 1'''),params).mappings().first()
        if not rec:return None
        params.update(recipient=rec['id'],party=rec['party_id'],channel=campaign['channel'])
        consent=session.scalar(text('''SELECT opt_in FROM party_consent WHERE tenant_id=:tenant AND party_id=:party AND channel=:channel
            AND valid_to IS NULL ORDER BY valid_from DESC LIMIT 1'''),params)
        phone=compose_phone(rec['phone_country_code'],rec['phone'])
        resolved=bindings(campaign['content_variable_bindings'],dict(party=dict(id=str(rec['party_id']),name=rec['name'],phone=phone,email=rec['email'],city=rec['city']),
            lead=dict(workItemId=str(rec['work_item_id'] or ''),number=rec['number'] or '',program=rec['program'],stage=rec['stage'])))
        skip='skipped_optout' if consent is not True else 'skipped_no_phone' if not phone else 'failed' if rec['merged_into_party_id'] or any(not value.strip() for value in resolved.values()) else None
        if skip:
            session.execute(text('''UPDATE campaign_recipient SET status=:status,error_code=:code,error_message=:error,resolved_variables=CAST(:variables AS jsonb)
                WHERE tenant_id=:tenant AND id=:recipient'''),dict(params,status=skip,code='recipient_unavailable' if rec['merged_into_party_id'] else 'missing_variables' if skip=='failed' else None,
                    error='Recipient unavailable' if rec['merged_into_party_id'] else 'Missing template values' if skip=='failed' else 'No current channel consent' if skip=='skipped_optout' else 'No valid phone',variables=json.dumps(resolved)))
            return dict(skipped=True)
        conv=session.scalar(text('''INSERT INTO tw_conversation(tenant_id,party_id,channel,is_unlinked) VALUES (:tenant,:party,:channel,:unlinked)
            ON CONFLICT(tenant_id,party_id,channel) DO UPDATE SET is_unlinked=EXCLUDED.is_unlinked RETURNING id'''),dict(params,unlinked=not rec['work_item_id']))
        msg=session.scalar(text('''INSERT INTO tw_message(tenant_id,conversation_id,direction,channel,kind,from_number,to_number,body,status,content_sid,content_variables,campaign_id,raw_payload)
            VALUES (:tenant,:conv,'outbound',:channel,'message',:sender,:phone,'','queued',:sid,CAST(:variables AS jsonb),:campaign,jsonb_build_object('origin','native_campaign')) RETURNING id'''),
            dict(params,conv=conv,sender=provider.e164(cfg.twilio_whatsapp_from if campaign['channel']=='whatsapp' else cfg.twilio_sms_from),phone=phone,sid=campaign['content_sid'],variables=json.dumps(resolved)))
        session.execute(text("UPDATE campaign_recipient SET status='sending',sending_at=now(),tw_message_id=:msg,resolved_variables=CAST(:variables AS jsonb) WHERE tenant_id=:tenant AND id=:recipient AND status='pending'"),dict(params,msg=msg,variables=json.dumps(resolved)))
        return dict(skipped=False,recipient=rec['id'],msg=msg,conv=conv,phone=phone,channel=campaign['channel'],content_sid=campaign['content_sid'],variables=resolved)


def finish(tenant,attempt,result):
    params=dict(tenant=tenant,id=attempt['msg'],recipient=attempt['recipient'],sid=result.sid,code=result.error_code,error=result.error_message,
        status='sent' if result.ok else 'queued' if result.uncertain else 'failed',recipient_status='sent' if result.ok else 'sending' if result.uncertain else 'failed')
    with tenant_session(tenant) as session:
        session.execute(text('UPDATE tw_message SET status=:status,provider_message_id=:sid,error_code=:code,error_message=:error WHERE tenant_id=:tenant AND id=:id'),params)
        session.execute(text("UPDATE campaign_recipient SET status=:recipient_status,error_code=:code,error_message=:error,sent_at=CASE WHEN :recipient_status='sent' THEN now() ELSE sent_at END WHERE tenant_id=:tenant AND id=:recipient"),params)
        if result.ok:session.execute(text("UPDATE tw_conversation SET last_message_text='[template]',last_message_at=now(),updated_at=now() WHERE tenant_id=:tenant AND id=:conv"),dict(params,conv=attempt['conv']))


def dispatch():
    cfg=provider.configured();tenant=default_tenant();start=monotonic();deadline=start+40;sent=0;skipped=0;uncertain=0
    with tenant_session(tenant) as session:
        # A crash may have occurred after provider acceptance. Never reset such a row to pending.
        session.execute(text("UPDATE campaign_recipient SET error_code='delivery_unconfirmed',error_message='Delivery needs review before retrying' WHERE tenant_id=:tenant AND status='sending' AND sending_at<now()-interval '10 minutes' AND error_code IS NULL"),dict(tenant=tenant))
        session.execute(text("UPDATE campaign SET status='running',started_at=COALESCE(started_at,now()) WHERE tenant_id=:tenant AND status='scheduled' AND (scheduled_at IS NULL OR scheduled_at<=now())"),dict(tenant=tenant))
        campaigns=session.scalars(text("SELECT id FROM campaign WHERE tenant_id=:tenant AND status='running' ORDER BY created_at,id"),dict(tenant=tenant)).all()
    for campaign in campaigns:
        for _ in range(100):
            if monotonic()>=deadline:break
            attempt=claim(tenant,campaign,cfg)
            if not attempt:break
            if attempt['skipped']:skipped+=1;continue
            result=provider.send(cfg,attempt['channel'],attempt['phone'],'',content_sid=attempt['content_sid'],variables=attempt['variables'])
            finish(tenant,attempt,result)
            sent+=int(result.ok);uncertain+=int(result.uncertain)
        if monotonic()>=deadline:break
    with tenant_session(tenant) as session:
        session.execute(text("UPDATE campaign c SET status='completed',completed_at=now() WHERE c.tenant_id=:tenant AND c.status='running' AND NOT EXISTS(SELECT 1 FROM campaign_recipient cr WHERE cr.tenant_id=:tenant AND cr.campaign_id=c.id AND cr.status IN ('pending','sending'))"),dict(tenant=tenant))
    return dict(ok=True,sent=sent,skipped=skipped,unconfirmed=uncertain,ms=round((monotonic()-start)*1000))
