"""Existing CRM Slack domain notifications; failures never undo committed writes."""
import json
import logging
import math
import re
from urllib.parse import quote, urlsplit
import httpx
from sqlalchemy import text
from ..config import get_settings
from .database import tenant_session

logger=logging.getLogger(__name__)


def rule_matches(filters,payload):
    for key,want in (filters or {}).items():
        if key.endswith('_lte'):
            actual=payload.get(key[:-4])
            if actual is None:return False
            try:
                if not math.isfinite(float(actual)) or not float(actual)<=float(want):return False
            except (ValueError,TypeError):return False
        elif key not in payload:return False
        elif isinstance(want,list):
            if payload[key] not in want:return False
        elif payload[key]!=want:return False
    return True


def render_template(template,event_type,payload):
    def value(key,fallback='—'):
        item=payload.get(key)
        return str(item) if item is not None else fallback
    link=None
    if payload.get('number'):
        kind='records' if event_type=='lead.created' else 'cases'
        link=get_settings().lead_management_web_app_url.rstrip('/')+'/'+kind+'/'+quote(str(payload['number']),safe='')
    if template and template.strip():
        title=re.sub(r'\{\{\s*([\w.]+)\s*\}\}',lambda m:value(m[1]),template)
        blocks=[{'type':'section','text':{'type':'mrkdwn','text':title}}]
    else:
        if event_type=='lead.created':
            title=f"🎯 New lead — {value('number','')}: {value('name','')}"
            fields=[('Name',value('name')),('Phone',value('phone')),('Email',value('email')),('Course',value('program')),('Source',value('sourceLabel',value('source')))]
        elif event_type=='case.opened':
            title=f"🆘 Case opened — {value('number','')}: {value('subject','')}"
            fields=[('Subject',value('subject')),('Category',value('category')),('Priority',value('priority')),('Requester',value('requesterName')),('Assignee',value('assigneeName','unassigned'))]
        elif event_type=='case.closed':
            title=f"✅ Case closed — {value('number','')}: {value('subject','')}"
            fields=[('Subject',value('subject')),('Resolution',value('resolution')),('Code',value('resolutionCode')),('Closed by',value('closedByName'))]
        else:return {'text':'Event: '+event_type,'blocks':[]}
        blocks=[{'type':'header','text':{'type':'plain_text','text':title}},
            {'type':'section','fields':[{'type':'mrkdwn','text':f'*{label}*\n{content}'} for label,content in fields]}]
    if link:
        blocks.extend([{'type':'actions','elements':[{'type':'button','text':{'type':'plain_text','text':'View in CRM'},'url':link,'style':'primary','action_id':'view_in_crm'}]},
            {'type':'context','elements':[{'type':'mrkdwn','text':f"<{link}|Open {value('number')} in CRM>"}]}])
    return {'text':title,'blocks':blocks}


def post_to_slack(url,payload):
    parsed=urlsplit(url)
    if parsed.scheme!='https' or parsed.hostname not in {'hooks.slack.com','hooks.slack-gov.com'} or parsed.username or parsed.password or parsed.port not in (None,443) or not parsed.path.startswith('/services/'):
        return {'httpStatus':0,'ok':False,'response':'Invalid Slack incoming webhook URL'}
    try:
        with httpx.Client(timeout=5,follow_redirects=False) as client:
            response=client.post(url,json=payload)
        return {'httpStatus':response.status_code,'ok':response.is_success and response.text.startswith('ok'),'response':response.text[:1000]}
    except httpx.HTTPError:
        # HTTP exception strings can contain secret webhook paths.
        return {'httpStatus':0,'ok':False,'response':'Slack request failed or timed out'}


def emit_event(tenant,event_type,payload,*,rule_id=None):
    deliveries=[]
    try:
        with tenant_session(tenant) as session:
            rules=[dict(row) for row in session.execute(text('SELECT id,filter,webhook_url,template FROM slack_rule WHERE tenant_id=:tenant AND event_type=:event AND enabled=true'+(' AND id=:rule' if rule_id else '')),dict(tenant=tenant,event=event_type,rule=rule_id)).mappings()]
        for rule in rules:
            if not rule['webhook_url']:result={'httpStatus':None,'ok':False,'response':'rule has no webhook_url'}
            elif not rule_matches(rule['filter'],payload):continue
            else:result=post_to_slack(rule['webhook_url'],render_template(rule['template'],event_type,payload))
            # Each delivery commits independently; one failed log cannot abort the others.
            try:
                with tenant_session(tenant) as session:
                    row=session.execute(text('''INSERT INTO slack_delivery_log(tenant_id,rule_id,event_type,status,http_status,response,context)
                        VALUES (:tenant,:rule,:event,:status,:http,:response,CAST(:context AS jsonb))
                        RETURNING id,status,http_status AS "httpStatus",response,sent_at AS "sentAt"'''),
                        dict(tenant=tenant,rule=rule['id'],event=event_type,status='ok' if result['ok'] else 'error',http=result['httpStatus'],response=result['response'],context=json.dumps(payload,default=str))).mappings().one()
                    deliveries.append(dict(row))
            except Exception:logger.warning('CRM Slack delivery log could not be saved')
    except Exception:logger.warning('CRM notification failed; originating record was preserved')
    return deliveries
