"""Record previews and explicit Slack shares using the existing field whitelist."""
import json
import logging
import re
from datetime import date,datetime
from decimal import Decimal,ROUND_HALF_UP
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from uuid import UUID
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,ConfigDict,Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from ..config import get_settings
from .database import tenant_session
from .identity import LeadAdmin
from .slack_targets import Surface,CATALOG
from .slack_workspace import bot_token,user_token
from .slack_api import post_destination
from .notifications import post_to_slack

router=APIRouter(prefix='/api/lead-management/share/slack',tags=['Lead Management Slack sharing'])
QUERIES=json.loads(Path(__file__).with_name('share_queries.json').read_text(encoding='utf-8'))
logger=logging.getLogger(__name__)


def load_record(session,user,surface,reference):
    try:value,column=UUID(reference),'id'
    except ValueError:
        if surface=='learners':raise HTTPException(404,'Record not found') from None
        value,column=reference,'number'
    row=session.execute(text(QUERIES[surface].replace('{column}',column)),dict(tenant=user.tenant_id,reference=value)).mappings().first()
    if not row:raise HTTPException(404,'Record not found')
    return dict(row)


def load_target(session,user,surface):
    row=session.execute(text('SELECT * FROM slack_share_target WHERE tenant_id=:tenant AND surface=:surface'),dict(tenant=user.tenant_id,surface=surface)).mappings().first()
    if not row or not row['enabled']:raise HTTPException(409,'Slack sharing is not configured for '+surface)
    return dict(row)


def format_date(value,clock=False):
    if not value:return None
    if isinstance(value,str):
        try:value=datetime.fromisoformat(value.replace('Z','+00:00'))
        except ValueError:return value
    # The existing UI formats dates using the application server's local zone.
    if isinstance(value,datetime) and value.tzinfo:value=value.astimezone()
    if not isinstance(value,(date,datetime)):return str(value)
    result=f'{value.day} {value.strftime("%b %Y")}'
    if clock and isinstance(value,datetime):result+=f', {value.hour%12 or 12}:{value.minute:02d} '+('am' if value.hour<12 else 'pm')
    return result


def money(value):
    if not value:return None
    amount=Decimal(str(value)).quantize(Decimal('.001'),rounding=ROUND_HALF_UP)
    number=format(amount,'f').rstrip('0').rstrip('.')
    whole,_,fraction=number.partition('.')
    last=whole[-3:];head=whole[:-3];groups=[]
    while head:groups.insert(0,head[-2:]);head=head[:-2]
    return '₹'+','.join(groups+[last])+('.'+fraction if fraction else '')


def field_value(surface,key,record):
    if key=='phone':return ' '.join(str(record.get(k) or '').strip() for k in ('phoneCountryCode','phone')).strip() or None
    if surface=='leads':
        if key=='source':return record.get('sourceLabel') if record.get('sourceLabel') is not None else record.get('source')
        if key=='stage':return record.get('stageLabel') if record.get('stageLabel') is not None else record.get('stage')
        if key=='value':return money(record.get('value'))
    if key in ('nextFollowupAt','demoAttendedAt','learnerSince'):return format_date(record.get(key))
    if surface=='cases':
        if key=='priority':return {1:'Urgent',2:'High',3:'Medium',4:'Low'}.get(record.get(key),str(record.get(key)))
        if key=='assigneeName':return record.get(key) or 'unassigned'
        if key in ('dueAt','createdAt'):return format_date(record.get(key),True)
    return record.get(key)


def render(surface,record,target,notes,shared_by):
    catalog={field['key']:field['label'] for field in CATALOG['fields'][surface]}
    fields=[]
    for key in target['field_keys']:
        if key not in catalog:continue
        value=field_value(surface,key,record)
        if value is not None and value!='':fields.append({'type':'mrkdwn','text':f'*{catalog[key]}*\n{value}'})
    if target['header_template']:
        title=re.sub(r'\{\{\s*([\w.]+)\s*\}\}',lambda m:str(record[m[1]]) if record.get(m[1]) is not None else '—',target['header_template'])
    else:
        title=f"📇 Lead — {record.get('number') or ''}: {record.get('name') or ''}" if surface=='leads' else f"🎓 Learner — {record.get('name') or ''}" if surface=='learners' else f"🆘 Case — {record.get('number') or ''}: {record.get('subject') or ''}"
    blocks=[{'type':'header','text':{'type':'plain_text','text':title}}]
    for index in range(0,len(fields),10):blocks.append({'type':'section','fields':fields[index:index+10]})
    if notes and notes.strip():blocks.extend([{'type':'divider'},{'type':'section','text':{'type':'mrkdwn','text':f'*Notes from {shared_by or "the team"}*\n{notes.strip()}'}}])
    key=record.get('partyId') if surface=='learners' else record.get('number')
    if key:
        path={'leads':'records','learners':'learners','cases':'cases'}[surface]
        url=get_settings().lead_management_web_app_url.rstrip('/')+'/'+path+'/'+quote(str(key),safe='')
        blocks.extend([{'type':'actions','elements':[{'type':'button','text':{'type':'plain_text','text':'View in CRM'},'url':url,'style':'primary','action_id':'view_in_crm'}]},
            {'type':'context','elements':[{'type':'mrkdwn','text':f'<{url}|Open in CRM>'}]}])
    return {'text':title,'blocks':blocks}


@router.get('/preview/{surface}/{reference}')
def preview(surface:Surface,reference:str,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        target=load_target(session,user,surface)
        if not target['webhook_url']:raise HTTPException(409,'Slack sharing is missing a webhook URL for '+surface)
        record=load_record(session,user,surface,reference)
    return {'target':dict(surface=surface,channel=target['channel'],fieldKeys=target['field_keys']),
        'preview':render(surface,record,target,None,user.name),
        'record':{key:value[:200]+'…' if isinstance(value,str) and len(value)>200 else value for key,value in record.items()}}


class Destination(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    kind:Literal['channel','user']
    id:str=Field(min_length=1,max_length=100,pattern=r'^[A-Z0-9]+$')
    name:str|None=Field(default=None,max_length=300)


class ShareBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    notes:str|None=Field(default=None,max_length=4000)
    destination:Destination|None=None


@router.post('/{surface}/{reference}')
def share(surface:Surface,reference:str,body:ShareBody,user:LeadAdmin):
    with tenant_session(user.tenant_id) as session:
        target=load_target(session,user,surface)
        record=load_record(session,user,surface,reference)
    payload=render(surface,record,target,body.notes,user.name)
    if body.destination:
        link=user_token(user)
        token=link['token'] if link else bot_token(user.tenant_id)
        mode='user' if link else 'bot'
        if not token:raise HTTPException(409,'Slack is not configured. Connect Slack or ask an administrator to connect the workspace.')
        destination={**body.destination.model_dump(),'as':mode}
        try:
            sent=post_destination(token,body.destination.model_dump(),payload)
            result=dict(ok=True,httpStatus=200,response=f"ok (ts={sent['ts']})")
        except HTTPException as error:result=dict(ok=False,httpStatus=error.status_code,response=error.detail)
    else:
        mode='webhook';destination={'kind':'webhook','channel':target['channel']}
        if not target['webhook_url']:raise HTTPException(409,'Slack sharing has no webhook URL and no destination was picked')
        result=post_to_slack(target['webhook_url'],payload)
    try:
        with tenant_session(user.tenant_id) as session:
            session.execute(text('''INSERT INTO slack_delivery_log(tenant_id,rule_id,event_type,status,http_status,response,context)
                VALUES (:tenant,NULL,:event,:status,:http,:response,CAST(:context AS jsonb))'''),
                dict(tenant=user.tenant_id,event='share.'+surface,status='ok' if result['ok'] else 'error',http=result['httpStatus'],response=result['response'],
                    context=json.dumps(dict(surface=surface,recordId=reference,sharedBy=user.name,notes=body.notes,mode=mode,destination=destination))))
    except SQLAlchemyError:logger.warning('Slack share delivery log could not be saved')
    if not result['ok']:raise HTTPException(502,'Slack rejected the message: '+result['response'])
    return {'ok':True}
